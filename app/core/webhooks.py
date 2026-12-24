"""Best-effort, post-commit notifications. Never log a URL, token or child data."""

import asyncio
import logging
from datetime import datetime
from uuid import uuid4

import httpx

from app.config import Settings

logger = logging.getLogger(__name__)


async def deliver(config: Settings, event_type: str, device_id: str, data: dict, now: datetime) -> None:
    if not config.webhook_url:
        return
    if event_type == "safety_alert":
        if data.get("event_type") not in ("safety_input", "safety_output"):
            return
        payload = {"event_type": data["event_type"], "detail": data["detail"]}
    elif event_type == "highlight_created":
        payload = {key: data[key] for key in (
            "clip_date", "duration_seconds", "transcript", "parent_comment", "score", "audio_url",
        )}
        payload["clip_id"] = data["id"]
    else:
        return
    event = {"event_id": str(uuid4()), "event_type": event_type, "device_id": device_id,
             "timestamp": now.astimezone().isoformat(), "data": payload}
    secret = config.webhook_secret.get_secret_value()
    headers = {"X-Webhook-Token": secret} if secret else {}
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            for attempt in range(2):
                try:
                    response = await client.post(config.webhook_url, json=event, headers=headers)
                except httpx.TransportError:
                    reason = "transport failure"
                else:
                    if 200 <= response.status_code < 300:
                        return
                    reason = f"HTTP {response.status_code}"
                    if not 500 <= response.status_code < 600:
                        break
                if attempt == 0:
                    await asyncio.sleep(1)
        logger.warning("Webhook %s failed (%s)", event_type, reason)
    except Exception as exc:
        logger.warning("Webhook %s failed (%s)", event_type, type(exc).__name__)
