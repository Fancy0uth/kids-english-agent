"""ESP32 simulator. Use --mic for Windows audio or --smoke for synthetic Mock turns."""

import argparse
import asyncio
import json
import math
import os
import re
from urllib.parse import urlsplit
import struct
import sys
import time

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

if __package__:
    from .duplex import DuplexGate, ReplyLatency
else:
    from duplex import DuplexGate, ReplyLatency

AUDIO = {"format": "pcm", "sample_rate": 16000, "channels": 1, "frame_duration": 60}
FRAME_SAMPLES = AUDIO["sample_rate"] * AUDIO["frame_duration"] // 1000
SILENT_FRAME = bytes(FRAME_SAMPLES * 2)
PC_VAD_SILENCE_MS = 200
PC_FRAME_MS = 20
MAX_LEADING_SILENCE_MS = 80


class _DirectConnection(connect):
    def process_redirect(self, exc):
        # Do not forward credentials to another WebSocket endpoint.
        return exc


def toy_socket(url: str, use_token: bool = False):
    if not use_token:
        return connect(url, close_timeout=3, compression=None)
    token = os.environ.get("TOY_DEVICE_TOKEN", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{24,128}", token):
        raise ValueError("Set TOY_DEVICE_TOKEN to the secret for this device")
    target = urlsplit(url)
    if (not target.hostname or target.username is not None or target.query or target.fragment
            or not (target.scheme == "wss" or (target.scheme == "ws"
                    and target.hostname in {"localhost", "127.0.0.1", "::1"}))):
        raise ValueError("Use a WSS or loopback WS address without credentials or query parameters")
    return _DirectConnection(url, additional_headers={"Authorization": "Bearer " + token},
                             compression=None, close_timeout=3, proxy=None)


class IdleTimeout(RuntimeError):
    """The server has released the session. Only a new keypress may reconnect."""


async def send(ws, kind, **fields):
    await ws.send(json.dumps({"type": kind, **fields}))


async def receive(ws):
    raw = await ws.recv()
    if isinstance(raw, bytes):
        return raw
    frame = json.loads(raw)
    if frame["type"] == "blocked" and frame.get("reason") == "idle_timeout":
        raise IdleTimeout("idle_timeout")
    if frame["type"] in ("blocked", "error"):
        raise RuntimeError(f"{frame.get('reason', frame['type'])} - {frame.get('message', frame.get('code'))}")
    return frame


async def handshake(ws, device_id, *, frame_ms=AUDIO["frame_duration"]):
    audio_params = {**AUDIO, "frame_duration": frame_ms}
    await send(ws, "hello", version=1, transport="websocket", device_id=device_id, audio_params=audio_params)
    reply = await receive(ws)
    if (not isinstance(reply, dict) or reply.get("type") != "hello"
            or reply.get("transport") != "websocket" or not reply.get("session_id")
            or reply.get("audio_params") != audio_params):
        raise RuntimeError("Unexpected hello or audio format")
    print(f"Connected ({reply['session_id']})")


async def send_audio(ws, *, highlight=False, auto=False):
    # The longer demo tone clears the 1.5-second selection threshold.
    frame = struct.pack(f"<{FRAME_SAMPLES}h", *(
        round(5000 * math.sin(2 * math.pi * 400 * n / 16000)) for n in range(FRAME_SAMPLES)
    ))
    mode = "auto" if auto else "manual"
    await send(ws, "listen", state="start", mode=mode)
    for _ in range(30 if highlight else 10):
        await ws.send(frame)
        await asyncio.sleep(AUDIO["frame_duration"] / 1000)
    if auto:
        for _ in range(38):  # 2280 ms, above the default 2200 ms
            await ws.send(SILENT_FRAME)
            await asyncio.sleep(AUDIO["frame_duration"] / 1000)
    await send(ws, "listen", state="stop", mode=mode)


async def read_turn(ws, *, verify=False):
    started = False
    packets = 0
    while True:
        frame = await receive(ws)
        if isinstance(frame, bytes):
            if verify and (not started or len(frame) != FRAME_SAMPLES * 2):
                raise RuntimeError("Unexpected binary frame")
            packets += 1
        elif frame["type"] == "stt":
            print("STT", frame["text"])
        elif frame["type"] == "tts":
            if frame["state"] == "start":
                started = True
            elif frame["state"] == "sentence_start":
                print("TTS", frame["text"])
            elif frame["state"] == "stop":
                if verify and not (started and packets):
                    raise RuntimeError("No audio received")
                print(f"Playback stopped ({packets} packets)")
                return


async def smoke(ws):
    await send(ws, "text_debug", text="Hello! I like music.")
    await read_turn(ws, verify=True)
    await send_audio(ws)
    await read_turn(ws, verify=True)
    print("Smoke passed")


async def interactive(ws):
    async def listen():
        while True:
            await read_turn(ws)

    print("Type a message, /audio, /auto, /highlight, /abort or /quit.")
    reader = asyncio.create_task(listen())
    try:
        while not reader.done():
            line = (await asyncio.to_thread(input, "> ")).strip()
            if reader.done() or line == "/quit":
                break
            if line == "/abort":
                await send(ws, "abort", reason="button_pressed")
            elif line in ("/audio", "/auto", "/highlight"):
                await send_audio(ws, highlight=line == "/highlight", auto=line == "/auto")
            elif line:
                await send(ws, "text_debug", text=line)
    finally:
        reader.cancel()
        try:
            await reader
        except asyncio.CancelledError:
            pass


def windows_audio(frame_ms):
    if __package__:
        from .windows_audio import WindowsAudio
    else:
        from windows_audio import WindowsAudio
    return WindowsAudio(frame_ms=frame_ms)


def console_key():
    import msvcrt
    if msvcrt.kbhit():
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):
            msvcrt.getwch()
        else:
            return key.lower()
    return ""


async def microphone(ws, audio, key_reader=console_key, *, resume=False):
    """Press Enter to start/stop a turn. Record only after explicit keyboard input."""
    recording = False
    playing = False
    awaiting = False
    if not resume:
        print("回车开始收音，再按回车提交。Esc 打断，Q 退出。建议佩戴耳机。")
        print("收音期间音频实时上传到网关。请等提示“正在收音”再说话。")

    async def start_recording():
        nonlocal recording, playing, awaiting
        playing = awaiting = False
        audio.start()
        recording = True
        await send(ws, "listen", state="start", mode="manual")
        print("\n正在收音并上传，按回车结束。")

    async def listen():
        nonlocal playing, awaiting
        while True:
            frame = await receive(ws)
            if isinstance(frame, bytes):
                if playing and not recording:
                    audio.play(frame)
            elif frame["type"] == "stt":
                print("你说", frame["text"])
            elif frame["type"] == "tts":
                state = frame["state"]
                if state == "start":
                    playing = awaiting and not recording
                    if playing:
                        print("玩偶 ", end="", flush=True)
                elif state == "sentence_start" and playing:
                    print(frame.get("text", ""), end="", flush=True)
                elif state == "stop" and playing:
                    playing = awaiting = False
                    print("\n按回车继续，Q 退出。")

    listener = asyncio.create_task(listen())
    try:
        if resume:
            await start_recording()
        while not listener.done():
            key = key_reader()
            if key in ("q", "\x03"):
                break
            if key == "\x1b":
                recording = playing = awaiting = False
                audio.abort()
                await send(ws, "abort", reason="button_pressed")
                print("\n已打断，按回车开始新一轮。")
            elif key == "\r":
                if recording:
                    for packet in audio.stop():
                        await ws.send(packet)
                    recording = False
                    awaiting = True
                    await send(ws, "listen", state="stop", mode="manual")
                    print("已停止收音。若环境太安静没有回复，可按回车再试。")
                else:
                    await start_recording()
            if recording:
                for packet in audio.read():
                    await ws.send(packet)
            await asyncio.sleep(0.01)
        if listener.done():
            listener.result()
    finally:
        listener.cancel()
        try:
            audio.close()
        finally:
            await asyncio.gather(listener, return_exceptions=True)


async def continuous_microphone(ws, audio, key_reader=console_key, *, resume=False):
    """One explicit opt-in. Capture even while playing, until paused or disconnected."""
    gate = DuplexGate(audio)
    latency = ReplyLatency()
    enabled = accepting = playing = False
    if not resume:
        print("连续对话 · 麦克风未开启。戴好耳机，按一次回车开始。")
    print(f"开启后持续上传声音，动态判停，起点 {PC_VAD_SILENCE_MS} 毫秒，想词时会多等一会儿。说话即可打断。")
    print("回车暂停或恢复 · Esc 取消当前轮并继续听 · Q 退出")

    async def start():
        nonlocal enabled, accepting, playing
        accepting = playing = False
        audio.prepare_playback()
        audio.start()
        await send(ws, "listen", state="start", mode="auto", continuous=True,
                   silence_duration_ms=PC_VAD_SILENCE_MS, adaptive=True)
        enabled = True
        print("\n正在收音并上传。请直接说话，句末无需按键。", flush=True)

    async def listen():
        nonlocal accepting, playing
        # Audio streams immediately. Print a complete line so late ASR cannot
        # split the toy's words when text and audio arrive out of order.
        reply = []
        trim_ms = 0
        silent_packet = bytes(audio.frame_bytes)
        while True:
            frame = await receive(ws)
            if not enabled:
                continue
            if isinstance(frame, bytes):
                if playing:
                    # Remove bounded digital padding only. One nonzero sample
                    # ends trimming for this reply, including its internal pauses.
                    if trim_ms >= audio.frame_ms and frame == silent_packet:
                        trim_ms -= audio.frame_ms
                        continue
                    trim_ms = 0
                    gate.before_playback()
                    audio.play(frame)
                    latency.queued(frame)
            elif frame["type"] == "vad":
                if frame["state"] == "start":
                    # Packet generation can finish earlier than local playback.
                    # Always flush the old audio, including after a normal tts.stop.
                    gate.interrupt()
                    latency.discard()
                    accepting = playing = False
                    print("\n在听…", flush=True)
                elif frame["state"] == "stop":
                    latency.commit()
                    accepting = True
            elif frame["type"] == "stt":
                print("你说", frame["text"], flush=True)
            elif frame["type"] == "tts":
                state = frame["state"]
                if state == "start" and accepting:
                    playing = True
                    trim_ms = MAX_LEADING_SILENCE_MS
                    reply.clear()
                elif state == "sentence_start" and playing:
                    reply.append(frame.get("text", ""))
                elif state == "stop":
                    if frame.get("discard_audio"):
                        gate.interrupt()
                        latency.discard()
                    elif playing and reply:
                        print("玩偶", "".join(reply), flush=True)
                    playing = accepting = False

    listener = asyncio.create_task(listen())
    try:
        if resume:
            await start()
        while not listener.done():
            key = key_reader()
            if key in ("q", "\x03"):
                break
            if key == "\r" and not enabled:
                await start()
            elif enabled and key in ("\r", "\x1b"):
                enabled = accepting = playing = False
                audio.stop()  # Discard the partial mic frame on pause or cancellation.
                gate.interrupt()
                latency.discard(clear_input=True)
                await send(ws, "abort", reason="button_pressed")
                if key == "\x1b":
                    await start()
                else:
                    print("\n已暂停，麦克风已关闭。按回车恢复，Q 退出。", flush=True)
            if enabled:
                gate.tick()
                packets = audio.read()
                # Backdate frames drained together, retaining their capture order.
                end = time.perf_counter() - len(packets) * audio.frame_ms / 1000
                for packet in packets:
                    end += audio.frame_ms / 1000
                    filtered = gate.capture(packet)
                    latency.capture(filtered, end, gate.noise)
                    await ws.send(filtered)
                elapsed = latency.poll(audio)
                if elapsed is not None:
                    print(f"说完到开始播放约 {elapsed:.2f} 秒", flush=True)
                    await send(ws, "playback", elapsed_ms=max(1, min(10000, round(elapsed * 1000))))
            await asyncio.sleep(0.005 if enabled else 0.05)
        if listener.done():
            listener.result()
    finally:
        listener.cancel()
        try:
            audio.close()
        finally:
            await asyncio.gather(listener, return_exceptions=True)


async def run_mic(url, device_id, audio, key_reader=console_key, *, continuous=False, use_token=False):
    """Keep the local console usable without keeping an idle cloud session alive."""
    resume = False
    while True:
        try:
            async with toy_socket(url, use_token) as ws:
                async with asyncio.timeout(25):
                    await handshake(ws, device_id, frame_ms=audio.frame_ms)
                talk = continuous_microphone if continuous else microphone
                await talk(ws, audio, key_reader, resume=resume)
                return
        except IdleTimeout:
            print("\n空闲会话已释放，麦克风已关闭。按回车重新连接并收音，Q 退出。")
            while True:
                key = key_reader()
                if key in ("q", "\x03"):
                    return
                if key == "\r":
                    print("正在重新连接，请等提示“正在收音”再说话。")
                    resume = True
                    break
                await asyncio.sleep(0.05)


async def run(args):
    if args.audio_check or args.mic:
        continuous = args.mic and not args.manual
        audio = windows_audio(PC_FRAME_MS if continuous else AUDIO["frame_duration"])
        audio.check()
        if args.audio_check:
            print("Windows 默认录音和播放设备支持 16 kHz 单声道 PCM16，未录音、未联网。")
            return
        if not sys.stdin.isatty():
            raise RuntimeError("请在交互式 PowerShell 窗口运行 --mic。")
        await run_mic(args.url, args.device_id or "pc-mic-001", audio, continuous=continuous, use_token=args.use_token)
        return
    async with toy_socket(args.url, args.use_token) as ws:
        async with asyncio.timeout(25):
            await handshake(ws, args.device_id or "toy-esp32-001")
        if args.smoke or args.audio_test or args.highlight_test:
            async with asyncio.timeout(45):
                if args.smoke:
                    await smoke(ws)
                else:
                    await send_audio(ws, highlight=args.highlight_test)
                    await read_turn(ws, verify=True)
        else:
            await interactive(ws)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="ws://127.0.0.1:8000/ws/device")
    parser.add_argument("--device-id", help="Default: pc-mic-001 for --mic, otherwise toy-esp32-001")
    parser.add_argument("--use-token", action="store_true", help="Read this device's bearer from TOY_DEVICE_TOKEN")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--mic", action="store_true", help="Continuous voice chat with Windows microphone and speakers")
    parser.add_argument("--manual", action="store_true", help="Use Enter for every turn with --mic")
    mode.add_argument("--audio-check", action="store_true", help="Check Windows PCM support without recording")
    mode.add_argument("--audio-test", action="store_true", help="Send a synthetic audio turn and exit")
    mode.add_argument("--highlight-test", action="store_true", help="Send a 1.8 s mock highlight demo")
    mode.add_argument("--smoke", action="store_true", help="Verify both text and synthetic audio turns")
    args = parser.parse_args()
    if args.manual and not args.mic:
        parser.error("--manual requires --mic")
    try:
        asyncio.run(run(args))
    except (KeyboardInterrupt, EOFError):
        pass
    except (OSError, WebSocketException, RuntimeError, ValueError) as exc:
        parser.exit(1, f"Toy connection failed - {exc or type(exc).__name__}\n")


if __name__ == "__main__":
    main()
