"""Version 1 xiaozhi-esp32 WebSocket transport. Binary messages carry raw audio."""

import asyncio
import json
import logging
from contextlib import ExitStack, suppress

from anyio import CancelScope
from fastapi import WebSocket, WebSocketDisconnect
from sqlalchemy.dialects.sqlite import insert
from starlette.websockets import WebSocketState

from app.api.access import device_authorized
from app.core.experience import current
from app.core.pcm import BUFFER_LIMIT
from app.core.device_id import valid_device_id
from app.core.device_registry import DeviceBusy, OnlineDevice
from app.core.realtime_bridge import RealtimeBridge
from app.db.models import DeviceProfile
from app.iot.codec import AudioCodec
from app.iot.mcp import DeviceTools

logger = logging.getLogger(__name__)


class ProtocolError(ValueError):
    pass


def control(message: dict) -> dict:
    if len(message.get("text") or "") > 16384:
        raise ProtocolError("Control frame too large")
    try:
        frame = json.loads(message.get("text") or "")
    except (ValueError, RecursionError) as exc:
        raise ProtocolError("Expected a JSON control frame") from exc
    if not isinstance(frame, dict):
        raise ProtocolError("Expected a JSON object")
    return frame


def negotiate(frame: dict) -> tuple[str, AudioCodec]:
    if (frame.get("type") != "hello" or type(frame.get("version")) is not int or frame["version"] != 1
            or frame.get("transport") != "websocket"):
        raise ProtocolError("Expected hello version 1 over websocket")
    device_id = frame.get("device_id")
    if not valid_device_id(device_id):
        raise ProtocolError("Invalid device_id")
    params = frame.get("audio_params")
    if not isinstance(params, dict):
        raise ProtocolError("Expected audio_params")
    try:
        codec = AudioCodec(format=params.get("format", "pcm"),
                           sample_rate=params.get("sample_rate", 16000),
                           channels=params.get("channels", 1),
                           frame_duration=params.get("frame_duration", 60))
    except ValueError as exc:
        raise ProtocolError(str(exc)) from exc
    return device_id, codec


class DeviceConnection:
    def __init__(self, ws: WebSocket, device_id: str, codec: AudioCodec, features: dict):
        self.ws = ws
        self.codec = codec
        state = ws.app.state
        self.registry = state.registry
        self.tools = DeviceTools(self.event) if features.get("mcp") is True else None
        self.can_report = False
        self.auto_listening = False
        self.continuous = False
        self.bridge = RealtimeBridge(device_id, self.audio, self.event, provider=state.provider,
                                     config=state.config, sessions=state.sessions, now=state.now,
                                     emotion=features.get("emotion") is True,
                                     milestone=self.tools.celebrate if self.tools else None)
        self.device = OnlineDevice(device_id, codec.format, self.bridge, self.disconnect,
                                   connected_at=state.now())
        self.closing = False

    async def audio(self, pcm: bytes) -> None:
        for frame in self.codec.encode(pcm):
            await self.ws.send_bytes(frame)

    async def event(self, event: dict) -> None:
        if self.closing:
            return
        if event["type"] == "vad":
            self.can_report = False
            if not self.continuous:
                return
            self.device.state = "listening"
        if event["type"] == "tts":
            state = event["state"]
            if state == "start":
                self.device.state = "speaking"
                self.can_report = self.bridge.pacing is not None
            elif state == "stop":
                self.device.state = "listening" if self.continuous else "idle"
                if event.get("discard_audio"):
                    self.can_report = False
                    self.codec.discard()
                else:
                    for frame in self.codec.flush():
                        await self.ws.send_bytes(frame)
            discard = self.continuous and event.get("discard_audio")
            event = {"type": "tts", "state": state, "text": event.get("text", "")}
            if discard:
                event["discard_audio"] = True
        await self.ws.send_json(event)

    async def disconnect(self) -> None:
        self.closing = True
        self.registry.unregister(self.device.device_id, self.device.session_id)
        self.codec.discard()
        try:
            await self.bridge.close()
        finally:
            if (self.ws.application_state == WebSocketState.CONNECTED
                    and self.ws.client_state == WebSocketState.CONNECTED):
                with suppress(WebSocketDisconnect):
                    await self.ws.close()

    async def run(self) -> None:
        state = self.ws.app.state
        current.set(state.experience)
        # The bridge loads the existing profile and stamps last_seen_at even on denial.
        async with state.sessions.begin() as db:
            await db.execute(insert(DeviceProfile).values(
                device_id=self.device.device_id, realtime_voice=state.config.realtime_voice,
            ).on_conflict_do_nothing(index_elements=["device_id"]))
        if not await self.bridge.start():
            return
        await self.registry.register(self.device)
        if self.closing or self.bridge.closed.is_set():
            return
        await self.ws.send_json({"type": "hello", "transport": "websocket",
                                 "session_id": self.device.session_id,
                                 "audio_params": self.codec.audio_params})
        if self.tools:
            await self.tools.initialize()
        # The watchdog and upstream reader can end an otherwise silent socket.
        reader = asyncio.create_task(self.read_device())
        closed = asyncio.create_task(self.bridge.closed.wait())
        try:
            await asyncio.wait((reader, closed), return_when=asyncio.FIRST_COMPLETED)
            if reader.done():
                reader.result()
        finally:
            reader.cancel()
            closed.cancel()
            with CancelScope(shield=True):
                await asyncio.gather(reader, closed, return_exceptions=True)

    async def read_device(self) -> None:
        while not self.closing and not self.bridge.closed.is_set():
            message = await self.ws.receive()
            if message["type"] == "websocket.disconnect":
                return
            if self.bridge.is_closing:
                # Continuous devices keep sending frames until they receive blocked.
                # Do not touch a closing upstream or close the socket ahead of that event.
                await self.bridge.closed.wait()
                return
            self.device.last_heartbeat_at = self.ws.app.state.now()
            if message.get("bytes") is not None:
                if len(message["bytes"]) > BUFFER_LIMIT:
                    raise ProtocolError("Audio packet too large")
                if self.device.state != "listening" and not self.auto_listening:
                    raise ProtocolError("Send listen.start before audio")
                try:
                    pcm = self.codec.decode(message["bytes"])
                except ValueError as exc:
                    raise ProtocolError(str(exc)) from exc
                await self.bridge.append_audio(pcm)
                continue
            frame = control(message)
            kind = frame.get("type")
            if kind == "listen" and frame.get("state") == "start":
                if frame.get("mode", "manual") not in ("auto", "manual"):
                    raise ProtocolError("Invalid listen mode")
                mode = frame.get("mode", "manual")
                continuous = frame.get("continuous", False)
                if type(continuous) is not bool or (continuous and mode != "auto"):
                    raise ProtocolError("Continuous listening requires auto mode and a boolean flag")
                silence_ms = frame.get("silence_duration_ms")
                if "silence_duration_ms" in frame and (
                    not continuous or type(silence_ms) is not int or not 200 <= silence_ms <= 6000
                ):
                    raise ProtocolError("silence_duration_ms requires continuous mode and an integer in 200..6000")
                adaptive = frame.get("adaptive", False)
                if type(adaptive) is not bool or (adaptive and not continuous):
                    raise ProtocolError("adaptive requires continuous mode and a boolean flag")
                self.auto_listening = mode == "auto"
                self.can_report = False
                await self.bridge.start_listening(mode, continuous=continuous, silence_ms=silence_ms,
                                                  adaptive=adaptive)
                self.continuous = continuous
                self.device.state = "listening"
            elif kind == "listen" and frame.get("state") == "stop":
                self.auto_listening = False
                if self.continuous:
                    await self.bridge.abort()
                    self.continuous = False
                    self.device.state = "idle"
                elif self.device.state == "listening":
                    self.device.state = "idle"
                    await self.bridge.commit_audio()
            elif kind == "playback":
                ms = frame.get("elapsed_ms")
                if type(ms) is not int or not 1 <= ms <= 10000:
                    raise ProtocolError("Expected elapsed_ms in 1..10000")
                if self.can_report and self.bridge.pacing:
                    self.ws.app.state.experience.latency.append(ms)
                    self.can_report = False
            elif kind == "mcp":
                if self.tools:
                    await self.tools.receive(frame.get("payload"))
            elif kind == "abort":
                self.auto_listening = False
                self.codec.discard()
                await self.bridge.abort()
                self.continuous = False
                self.device.state = "idle"
            elif kind == "text_debug":
                self.auto_listening = False
                text = frame.get("text")
                if not isinstance(text, str) or not text.strip():
                    raise ProtocolError("Expected non-empty text")
                if self.continuous or self.device.state == "listening":
                    await self.bridge.abort()
                    self.continuous = False
                    self.device.state = "idle"
                await self.bridge.send_text(text)
            elif kind in ("ping", "heartbeat"):
                await self.ws.send_json({"type": "pong"})
            else:
                raise ProtocolError("Unknown control frame")


async def ws_device(ws: WebSocket) -> None:
    await ws.accept()
    connection = None
    lifetime = ExitStack()
    try:
        try:
            first = await asyncio.wait_for(ws.receive(), timeout=10)
        except TimeoutError as exc:
            raise ProtocolError("Handshake timeout") from exc
        if first["type"] == "websocket.disconnect":
            return
        hello = control(first)
        if not device_authorized(ws, hello.get("device_id")):
            raise ProtocolError("Device authentication failed")
        device_id, codec = negotiate(hello)
        features = hello.get("features")
        lifetime.enter_context(ws.app.state.registry.use_device(device_id))
        connection = DeviceConnection(ws, device_id, codec, features if isinstance(features, dict) else {})
        await connection.run()
    except WebSocketDisconnect:
        pass
    except (DeviceBusy, ProtocolError) as exc:
        with suppress(WebSocketDisconnect):
            message = "Device is busy" if isinstance(exc, DeviceBusy) else str(exc)
            await ws.send_json({"type": "error", "message": message})
            await ws.close(code=1008)
    except Exception as exc:
        logger.error("Device session failed (%s)", type(exc).__name__)
        if ws.application_state == WebSocketState.CONNECTED:
            with suppress(WebSocketDisconnect):
                await ws.send_json({"type": "error", "message": "Realtime session unavailable"})
                await ws.close(code=1011)
    finally:
        with lifetime, CancelScope(shield=True):
            if connection:
                try:
                    await connection.disconnect()
                finally:
                    await connection.bridge.wait_for_background()
