"""Local configuration inspection and optional non-personal Bailian connectivity probe."""

import argparse
import asyncio
from urllib.parse import urlsplit

from app.config import WORKSPACE_HOST, Settings, settings
from app.core.memory_extractor import analyze
from app.realtime.base import create_voice_provider


def issues(config: Settings) -> list[str]:
    errors = []
    if config.mock_mode:
        errors.append("MOCK_MODE 仍为 true，真实联调请改成 false。")
    if config.voice_pipeline_mode != "realtime":
        errors.append("VOICE_PIPELINE_MODE 必须为 realtime。")
    if (not config.realtime_model.startswith(("qwen3.8-omni-", "qwen3.5-omni-"))
            or "-realtime" not in config.realtime_model):
        errors.append("此检查适用于千问 3.8 / 3.5 Omni 实时模型，请核对 REALTIME_MODEL。")
    if not config.realtime_voice.strip():
        errors.append("REALTIME_VOICE 不能为空，推荐 Tina。")
    if not config.memory_llm_model.startswith("qwen") or "-realtime" in config.memory_llm_model:
        errors.append("请核对 MEMORY_LLM_MODEL 是否为支持 JSON 输出的千问模型。")
    ws = urlsplit(config.realtime_ws_url)
    text = urlsplit(config.memory_llm_base_url)
    for label, url, scheme, path in (
        ("语音", ws, "wss", "/api-ws/v1/realtime"),
        ("文本", text, "https", "/compatible-mode/v1"),
    ):
        if (not WORKSPACE_HOST.fullmatch(url.netloc.lower()) or url.netloc.lower().startswith("trial.")
                or url.scheme != scheme or url.path.rstrip("/") != path or url.fragment):
            errors.append(f"{label}地址无效，请填写专属 DASHSCOPE_API_HOST 并检查独立 URL 配置。")
    if not config.realtime_key():
        errors.append("缺少语音密钥，请填写 DASHSCOPE_API_KEY 或 REALTIME_API_KEY。")
    if not config.memory_key():
        errors.append("缺少慢脑密钥，请填写 DASHSCOPE_API_KEY 或 MEMORY_LLM_API_KEY。")
    return errors


async def probe(config: Settings) -> bool:
    async def realtime():
        session = await create_voice_provider(config).connect(config.realtime_model)
        try:
            await session.update_session("Speak briefly and gently in English.", config.realtime_voice)
        finally:
            await session.close()

    async def memory():
        await analyze("I like trains.", "What color is your train?", config,
                      {"open_memories": [], "due_notes": []})

    success = True
    for label, operation in (("语音会话确认", realtime), ("慢脑 JSON 校验", memory)):
        try:
            async with asyncio.timeout(35):
                await operation()
        except Exception as exc:
            success = False
            status = getattr(exc, "status_code", None) or getattr(getattr(exc, "response", None), "status_code", None)
            http = f" HTTP {status}" if isinstance(status, int) else ""
            print(f"{label}失败 ({type(exc).__name__}{http})。请检查网络、空间、密钥、模型权限和额度。")
        else:
            print(f"{label}通过。")
    return success


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", help="连接百炼并发送固定示例文本，可能计费")
    args = parser.parse_args()
    print(f"实时模型 {settings.realtime_model} / {settings.realtime_voice}")
    print(f"慢脑模型 {settings.memory_llm_model}")
    errors = issues(settings)
    if errors:
        for error in errors:
            print("-", error)
        raise SystemExit(1)
    print("本地配置检查通过，未验证模型权限。")
    if args.live and not asyncio.run(probe(settings)):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
