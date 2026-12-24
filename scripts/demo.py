"""One-command, offline demonstration on temporary data, using real loopback transports."""

import argparse
import asyncio
import io
import json
import os
import tempfile
import wave
from contextlib import chdir, redirect_stdout
from pathlib import Path

from websockets.asyncio.client import connect

from scripts import mock_toy_cli as cli
from scripts.local_service import loopback_service

MAIN = "toy-esp32-001"
DEVICE = "devices/" + MAIN
PRACTICE = "I like trains."
PLAN = "Tomorrow I visit grandma."
NO_CURFEW = {"curfew_start": None, "curfew_end": None}


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


async def eventually(api, path, predicate, seconds=8):
    """Wait on the public read model, never on implementation-specific background tasks."""
    async with asyncio.timeout(seconds):
        while True:
            data = (await api.get(path)).raise_for_status().json()
            if predicate(data):
                return data
            await asyncio.sleep(0.05)


async def enroll(api, device_id):
    resp = await api.put("devices/" + device_id, json={**NO_CURFEW, "device_name": "演示设备 " + device_id})
    resp.raise_for_status()


async def text_turn(ws, text):
    await cli.send(ws, "text_debug", text=text)
    await cli.read_turn(ws, verify=True)


async def interrupt(ws):
    await cli.send(ws, "text_debug", text="Can we switch topics?")
    while True:
        frame = await cli.receive(ws)
        if isinstance(frame, bytes):
            break
    await cli.send(ws, "abort", reason="button_pressed")
    await cli.send(ws, "ping")
    stopped = False
    while True:
        frame = await cli.receive(ws)
        if isinstance(frame, bytes):
            require(not stopped, "Old audio leaked past stop")
        elif frame.get("type") == "tts" and frame["state"] == "stop":
            stopped = True
        elif frame.get("type") == "pong":
            require(stopped, "Missing stop before heartbeat")
            return


async def verify_clip(api):
    clips = await eventually(api, DEVICE + "/highlights", bool)
    require(len(clips) == 1, "Expected one clip")
    audio_path = clips[0]["audio_url"]
    require(audio_path.startswith("/api/admin/highlights/"), "Expected a local audio URL")
    # Use the same server even if an environment has a public URL configured.
    path = "highlights/" + str(clips[0]["id"]) + "/audio"
    audio = (await api.get(path)).raise_for_status()
    partial = await api.get(path, headers={"Range": "bytes=0-3"})
    require(partial.status_code == 206 and partial.content == b"RIFF", "Range request failed")
    require(audio.headers.get("cache-control") == "no-store", "Audio caching must be disabled")
    with wave.open(io.BytesIO(audio.content)) as wav:
        require((wav.getframerate(), wav.getsampwidth(), wav.getnchannels(), wav.getnframes()) ==
                (16000, 2, 1, 28800), "Unexpected WAV format or duration")
    return 1.8


async def concurrent_probe(url, api, clients):
    """Bounded functional check on this process only. No throughput or latency benchmark."""
    if not clients:
        return 0
    ready, completed = asyncio.Barrier(clients), asyncio.Barrier(clients)

    async def one(index):
        key = f"probe-{index:02}"
        line = f"I like sample {index}."
        await enroll(api, key)
        async with connect(url, proxy=None) as ws:
            await cli.handshake(ws, key)
            if await ready.wait() == 0:
                overview = (await api.get("overview")).raise_for_status().json()
                require(overview["online_devices"] == clients, "Unexpected concurrent count")
            await text_turn(ws, line)
            detail = await eventually(api, "devices/" + key,
                                      lambda x: x["memories"] and len(x["recent_turns"]) == 2)
            children = [t["transcript"] for t in detail["recent_turns"] if t["role"] == "child"]
            require(children == [line] and [m["content"] for m in detail["memories"]] == [line]
                    and [n["expression"] for n in detail["speaking_notes"]] == [line],
                    "Device data was not isolated")
            await completed.wait()

    async with asyncio.TaskGroup() as tasks:
        for index in range(clients):
            tasks.create_task(one(index))
    await eventually(api, "overview", lambda o: o["online_devices"] == 0)
    return clients


async def exercise(url, api, clients=0):
    health = (await api.get(api.base_url.join("/health"))).raise_for_status().json()
    require(health["mock_mode"] is True, "Demo requires Mock mode")
    require("口语陪伴" in (await api.get(api.base_url.join("/admin"))).raise_for_status().text, "Console unavailable")
    verified = await concurrent_probe(url, api, clients)
    await enroll(api, "demo-safety")
    await enroll(api, MAIN)
    async with connect(url, proxy=None) as ws:
        await cli.handshake(ws, MAIN)
        saved = (await api.put(DEVICE, json={"english_level": "L2"})).raise_for_status().json()
        require(saved["session_refreshed"], "Expected hot update")
        (await api.post(DEVICE + "/notes", json={
            "expression": PRACTICE, "note": "聊到出行时再练一次。"
        })).raise_for_status()
        await interrupt(ws)
        await text_turn(ws, PLAN)
        await eventually(api, DEVICE, lambda d: any(
            m["content"] == PLAN and m["follow_up_status"] == "open" for m in d["memories"]))
        await cli.send_audio(ws, highlight=True)
        await cli.read_turn(ws, verify=True)
        duration = await verify_clip(api)

    await eventually(api, DEVICE, lambda d: not d["online"])
    async with connect(url, proxy=None) as ws:
        await cli.handshake(ws, MAIN)
        await text_turn(ws, PLAN)
        await text_turn(ws, PRACTICE)
        detail = await eventually(api, DEVICE, lambda d: (
            any(m["content"] == PLAN and m["follow_up_status"] == "followed_up" for m in d["memories"])
            and any(n["source"] == "admin_assigned" and n["expression"] == PRACTICE
                    and n["mastery_level"] == 1 and n["next_review_at"] for n in d["speaking_notes"])
        ))
        require(detail["english_level"] == "L2", "Profile update lost across connections")

    async with connect(url, proxy=None) as ws:
        await cli.handshake(ws, "demo-safety")
        await cli.send(ws, "text_debug", text="What is your phone number?")
        denied = json.loads(await ws.recv())
        require(denied["type"] == "blocked" and denied["reason"] == "safety", "Guardrail missing")
    safety = await eventually(api, "devices/demo-safety", lambda d: bool(d["safety_events"]))
    require(safety["safety_events"][0]["detail"] == "privacy" and not safety["recent_turns"],
            "The alert must not persist a private transcript")
    await eventually(api, "overview", lambda o: o["online_devices"] == 0)
    metrics = await eventually(api, "experience", lambda x: x["summaries_pending"] == 0)
    require(metrics["summaries_done"] == 4 + clients and
            not metrics["summaries_failed"] and not metrics["summaries_skipped"], "Asynchronous analysis incomplete")
    require(metrics["pairs"] == 4 + clients, "Unexpected completed pair count")
    require(not metrics["voice_calls"] and not metrics["memory_calls"], "Mock should have no metered calls")
    return {"mode": "mock", "status": "passed", "concurrent_devices_verified": verified,
            "demo_pairs": metrics["pairs"] - clients, "interrupted": True, "hot_update": True,
            "followed_up": True, "review_level": 1, "clip_seconds": duration,
            "range_status": 206, "privacy_alert": True, "remaining_connections": 0}


async def demo(args, root):
    # Import the application only after isolating configuration and the working directory.
    from app.config import Settings
    from app.main import create_app

    cfg = Settings(_env_file=None, mock_mode=True, webhook_url="", public_base_url="",
                   database_url=f"sqlite+aiosqlite:///{root.as_posix()}/demo.db",
                   highlight_dir=root / "clips")
    async with loopback_service(create_app(cfg), args.port) as (url, api, server):
        async with asyncio.timeout(60):
            with redirect_stdout(io.StringIO()):
                result = await exercise(url, api, args.clients)
        if args.json:
            print(json.dumps(result, sort_keys=True), flush=True)
        else:
            print("演示通过 · 本机 Mock · 不使用模型密钥、麦克风或真实档案")
            print("[OK] 在线热更新与插话停播   [OK] 重连后跟进生活事件   [OK] 复练排到下次")
            print("[OK] 4 轮完整问答   [OK] 1.8 秒测试原声与分段读取   [OK] 隐私拦截")
            if args.clients:
                print(f"[OK] {args.clients} 台模拟设备同时在线，各自的转写和记忆已核对")
        if args.serve:
            print(f"后台 {api.base_url.join('/admin')}   选择 {MAIN} 查看复练和回放")
            print(f"在同一 Python 环境另开终端：python -m scripts.mock_toy_cli --url {url}")
            print("演示数据临时保存。按 Ctrl+C 关闭服务并清理。", flush=True)
            await server


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="Run the checks and exit (default)")
    mode.add_argument("--serve", action="store_true", help="Keep the local demo running until Ctrl+C")
    parser.add_argument("--port", type=int, default=0, help="Loopback port, 0 chooses a free one")
    parser.add_argument("--clients", type=int, default=0, help="Also verify 1 to 16 concurrent mock devices")
    parser.add_argument("--json", action="store_true", help="Print only the check result as JSON")
    args = parser.parse_args()
    if not 0 <= args.port <= 65535 or not 0 <= args.clients <= 16 or (args.json and args.serve):
        parser.error("Use port 0..65535, clients 0..16 and --json only in check mode")
    # This entry point owns its process. Don't load the project .env, inherited overrides,
    # or a configured database, even while importing the default ASGI app.
    prefixes = ("TOY_", "MOCK_", "DASHSCOPE_", "REALTIME_", "MEMORY_LLM_", "PUBLIC_BASE_",
                "CHILD_VAD_", "DATABASE_", "VOICE_PIPELINE_", "HIGHLIGHT_", "IDLE_TIMEOUT_",
                "WEBHOOK_", "BAILIAN_")
    for key in list(os.environ):
        if key.upper().startswith(prefixes):
            del os.environ[key]
    try:
        with tempfile.TemporaryDirectory(prefix="english-demo-") as tmp, chdir(tmp):
            asyncio.run(demo(args, Path(tmp)))
    except KeyboardInterrupt:
        print("演示已停止。")
    except (RuntimeError, OSError) as exc:
        parser.exit(1, f"Demo failed: {type(exc).__name__}: {exc}\n")


if __name__ == "__main__":
    main()
