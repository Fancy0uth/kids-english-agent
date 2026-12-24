"""Keep real notification endpoints and children's audio out of local test runs."""

import pytest


@pytest.fixture(autouse=True)
def isolated_settings(monkeypatch, tmp_path):
    monkeypatch.setenv("TOY_ADMIN_PASSWORD", "")
    monkeypatch.setenv("TOY_DEVICE_TOKENS", "{}")
    monkeypatch.delenv("TOY_DEVICE_TOKEN", raising=False)
    monkeypatch.setenv("HIGHLIGHT_DIR", str(tmp_path / "highlights"))
    monkeypatch.setenv("HIGHLIGHT_RETENTION_DAYS", "30")
    for key in ("DASHSCOPE_API_HOST", "DASHSCOPE_API_KEY", "REALTIME_API_KEY", "MEMORY_LLM_API_KEY"):
        monkeypatch.setenv(key, "")
    monkeypatch.setenv("WEBHOOK_URL", "")
    monkeypatch.setenv("WEBHOOK_SECRET", "")
    monkeypatch.setenv("PUBLIC_BASE_URL", "")
    monkeypatch.setenv("VOICE_PIPELINE_MODE", "realtime")
    monkeypatch.setenv("CHILD_VAD_SILENCE_MS", "2200")
