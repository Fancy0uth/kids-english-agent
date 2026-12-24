"""No outgoing network traffic. Validate serialized payloads and bounded delivery."""

from datetime import datetime
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import httpx
import pytest

from app.config import Settings
from app.core import webhooks

NOW = datetime(2026, 6, 12, 13, 40)
ALERT = {"event_type": "safety_input", "detail": "privacy"}
CLIP = {"id": 3, "clip_date": "2026-06-12", "duration_seconds": 3.0, "transcript": "I like music.",
        "parent_comment": "模拟点评", "score": 87, "score_reason": "internal",
        "audio_url": "/api/admin/highlights/3/audio"}


@pytest.fixture
def hook(monkeypatch):
    client = AsyncMock()
    client.__aenter__.return_value = client
    factory = Mock(return_value=client)
    sleep = AsyncMock()
    monkeypatch.setattr(webhooks.httpx, "AsyncClient", factory)
    monkeypatch.setattr(webhooks.asyncio, "sleep", sleep)
    cfg = Settings(_env_file=None, webhook_url="https://example.test/notify", webhook_secret="hidden-value")
    return cfg, factory, client.post, sleep


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["safety_input", "safety_output", "highlight_created"])
async def test_webhook_contract_and_retry_id(hook, kind):
    cfg, factory, post, sleep = hook
    post.side_effect = [httpx.Response(503), httpx.Response(204)]
    event_type = "highlight_created" if kind == "highlight_created" else "safety_alert"
    data = CLIP if kind == "highlight_created" else {**ALERT, "event_type": kind}
    await webhooks.deliver(cfg, event_type, "demo", data, NOW)
    factory.assert_called_once_with(timeout=5.0)
    sleep.assert_awaited_once_with(1)
    first, retry = post.await_args_list
    assert first == retry and first.args == (cfg.webhook_url,)
    assert first.kwargs["headers"] == {"X-Webhook-Token": "hidden-value"}
    body = first.kwargs["json"]
    assert set(body) == {"timestamp", "event_id", "event_type", "device_id", "data"}
    assert body["device_id"] == "demo" and body["event_type"] == event_type
    assert UUID(body["event_id"]).version == 4
    assert datetime.fromisoformat(body["timestamp"]) == NOW.astimezone()
    if kind == "highlight_created":
        assert body["data"] == {**{k: v for k, v in CLIP.items() if k not in ("score_reason", "id")},
                                "clip_id": 3}
    else:
        assert body["data"] == data
    assert "hidden-value" not in repr(cfg)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure,count", [
    (httpx.ConnectError("sensitive-url"), 2), (httpx.ReadTimeout("sensitive-url"), 2),
    (httpx.Response(500), 2), (httpx.Response(429), 1), (httpx.Response(401), 1),
    (httpx.Response(302), 1), (ValueError("sensitive-url"), 1),
])
async def test_delivery_failures_are_bounded_and_redacted(hook, caplog, failure, count):
    cfg, _, post, sleep = hook
    cfg = Settings(_env_file=None, webhook_url=cfg.webhook_url)
    post.side_effect = [failure, failure]
    await webhooks.deliver(cfg, "safety_alert", "device", ALERT, NOW)
    assert post.await_count == count and sleep.await_count == count - 1
    assert post.await_args.kwargs["headers"] == {}
    assert "WARNING" in caplog.text and "sensitive-url" not in caplog.text


@pytest.mark.asyncio
async def test_nothing_sent_when_off_or_routine(hook):
    cfg, factory, _, _ = hook
    for kind in ("curfew", "idle_timeout", "daily_limit"):
        await webhooks.deliver(cfg, "safety_alert", "toy", {"event_type": kind, "detail": kind}, NOW)
    await webhooks.deliver(cfg, "unrecognized", "toy", {}, NOW)
    cfg.webhook_url = ""
    await webhooks.deliver(cfg, "highlight_created", "toy", CLIP, NOW)
    factory.assert_not_called()
