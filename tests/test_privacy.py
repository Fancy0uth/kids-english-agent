"""History cleanup must never reset another child or bypass the active time budget."""

import asyncio
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from starlette.websockets import WebSocketDisconnect

from app.config import Settings
from app.core import memory_extractor
from app.core.highlights import clip_path, save_highlight
from app.core.memory_extractor import HighlightEval
from app.db.models import ChildMemory, ConversationTurn, DeviceProfile, HighlightClip, SafetyEvent, SpeakingNote
from app.main import create_app
from tests.local_client import LoopbackClient

NOW = datetime(2026, 5, 20, 12)
KEY = "AA:BB:CC:DD:EE:FF"
PATH = "/api/admin/devices/" + KEY
RESET = PATH + "/clear-history"
CONFIRM = {"confirm_device_id": KEY}
HELLO = dict(type="hello", version=1, device_id=KEY, transport="websocket", audio_params={})


@pytest.fixture
def peer(tmp_path):
    cfg = Settings(_env_file=None, mock_mode=True,
                   database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/reset.db")
    with LoopbackClient(create_app(cfg, now=lambda: NOW)) as client:
        for key in (KEY, "beta"):
            resp = client.put("/api/admin/devices/" + key, json={
                "device_name": "Personal", "child_nickname": "Demo", "child_age": 7, "english_level": "L2",
                "daily_limit_minutes": 12, "curfew_start": "21:15", "curfew_end": "06:45",
                "realtime_model": "alt", "custom_system_prompt": "Talk about pets.",
            })
            assert resp.status_code == 200
        yield client


async def populate(state, key):
    async with state.sessions.begin() as db:
        profile = await db.scalar(select(DeviceProfile).filter_by(device_id=key))
        profile.used_seconds_today = 100
        db.add_all([
            ChildMemory(device_id=key, category="interest", content="Cats"),
            ConversationTurn(device_id=key, role="child", transcript="Hi"),
            SpeakingNote(device_id=key, expression="red", note="colors"),
            SafetyEvent(device_id=key, event_type="idle_timeout", detail="idle_timeout"),
        ])
    return await save_highlight(state.sessions, state.config, key, NOW.date(), NOW, "I like cats",
                                b"\x01\x10" * 24000, HighlightEval(
                                    is_highlight=True, score=80, score_reason="sample", parent_comment="Example"))


def test_private_reset_is_scoped_and_idempotent(peer):
    state = peer.app.state
    first = peer.portal.call(populate, state, KEY)
    other = peer.portal.call(populate, state, "beta")
    file = clip_path(state.config, KEY, NOW.date())
    orphan = file.with_name("2026-05-18.wav")
    keep = file.with_name("notes.txt")
    orphan.write_bytes(b"interrupted")
    keep.write_text("unrelated", encoding="utf-8")
    assert peer.get(first["audio_url"]).is_success
    result = peer.post(RESET, json=CONFIRM)
    assert result.status_code == 200
    assert result.json()["removed"] == dict(audio_files=2, highlight_clip=1, conversation_turn=1,
                                            child_memory=1, speaking_note=1, safety_event=1)
    assert not file.exists() and not orphan.exists() and keep.is_file()
    detail = peer.get(PATH).json()
    assert detail["child_nickname"] == "乐乐" and detail["child_age"] == 6 and detail["english_level"] == "L1"
    assert detail["custom_system_prompt"] is detail["realtime_model"] is detail["realtime_voice"] is None
    assert detail["daily_limit_minutes"] == 12 and detail["used_seconds_today"] == 100
    assert (detail["curfew_start"], detail["curfew_end"]) == ("21:15", "06:45")
    for collection in ("recent_turns", "memories", "speaking_notes", "safety_events"):
        assert detail[collection] == []
    assert peer.get(first["audio_url"]).status_code == 404
    assert peer.get(other["audio_url"]).status_code == 200
    assert peer.get("/api/admin/devices/beta").json()["child_nickname"] == "Demo"
    assert not any(peer.post(RESET, json=CONFIRM).json()["removed"].values())
    assert peer.delete(PATH).status_code == 405


def test_confirm_exact_id_and_require_offline(peer):
    for body in ({}, {"confirm_device_id": "beta"}, {**CONFIRM, "extra": True}):
        assert peer.post(RESET, json=body).status_code == 422
    assert peer.post("/api/admin/devices/unknown/clear-history",
                     json={"confirm_device_id": "unknown"}).status_code == 404
    with peer.websocket_connect("/ws/device") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["type"] == "hello"
        assert peer.post(RESET, json=CONFIRM).status_code == 409
        assert peer.get(PATH).json()["child_nickname"] == "Demo"


def test_late_summary_cannot_recreate_history(peer, monkeypatch):
    started, unlock = asyncio.Event(), asyncio.Event()
    original = memory_extractor.extract_memories

    async def delayed(*args):
        started.set()
        await asyncio.wait_for(unlock.wait(), 6)
        return await original(*args)

    async def wait_started():
        await asyncio.wait_for(started.wait(), 3)

    monkeypatch.setattr(memory_extractor, "extract_memories", delayed)
    with peer.websocket_connect("/ws/device") as ws:
        ws.send_json(HELLO)
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({"type": "text_debug", "text": "I like cats."})
        peer.portal.call(wait_started)
        try:
            assert peer.post(PATH + "/disconnect").json()["disconnected"]
            assert not peer.get(PATH).json()["online"]
            assert peer.post(RESET, json=CONFIRM).status_code == 409
        finally:
            peer.portal.call(unlock.set)
    assert peer.post(RESET, json=CONFIRM).status_code == 200
    assert peer.get(PATH).json()["memories"] == []


def test_reconnect_and_other_writes_during_reset(peer):
    guard = peer.app.state.registry.use_device(KEY, exclusive=True)
    peer.portal.call(guard.__enter__)
    try:
        assert peer.put(PATH, json={}).status_code == 409
        assert peer.post(PATH + "/reset-usage").status_code == 409
        assert peer.post(RESET, json=CONFIRM).status_code == 409
        assert peer.put("/api/admin/devices/beta", json={}).is_success
        with peer.websocket_connect("/ws/device") as ws:
            ws.send_json(HELLO)
            assert ws.receive_json() == {"type": "error", "message": "Device is busy"}
            with pytest.raises(WebSocketDisconnect):
                ws.receive_json()
    finally:
        peer.portal.call(guard.__exit__, None, None, None)
    assert peer.put(PATH, json={}).is_success


def test_failed_file_operation_leaves_retryable_state(peer, monkeypatch):
    state = peer.app.state
    clip = peer.portal.call(populate, state, KEY)
    path = clip_path(state.config, KEY, NOW.date())
    original = Path.unlink

    def deny(self, *args, **kwargs):
        if self == path:
            raise PermissionError(str(path))
        return original(self, *args, **kwargs)

    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", deny)
        result = peer.post(RESET, json=CONFIRM)
    assert result.status_code == 503 and str(path) not in result.text
    assert peer.get(PATH).json()["recent_turns"]
    assert peer.get(clip["audio_url"]).is_success
    assert peer.post(RESET, json=CONFIRM).is_success


def test_mismatched_path_cannot_delete_an_arbitrary_file(peer, tmp_path):
    state = peer.app.state
    clip = peer.portal.call(populate, state, KEY)
    outside = tmp_path / "private.wav"
    outside.write_bytes(b"outside")

    async def change_path():
        async with state.sessions.begin() as db:
            row = await db.get(HighlightClip, clip["id"])
            row.file_path = str(outside)

    peer.portal.call(change_path)
    assert peer.post(RESET, json=CONFIRM).status_code == 503
    assert outside.read_bytes() == b"outside"


def test_expired_audio_is_not_served_while_idle(peer):
    state = peer.app.state
    clip = peer.portal.call(populate, state, KEY)
    state.now = lambda: NOW + timedelta(days=29)
    assert peer.get(clip["audio_url"], headers={"Range": "bytes=0-3"}).status_code == 206
    state.now = lambda: NOW + timedelta(days=30)
    assert peer.get(PATH + "/highlights").json() == []
    assert peer.get(clip["audio_url"], headers={"Range": "bytes=0-3"}).status_code == 404


def test_privacy_panel_and_offline_assets(peer):
    admin = peer.get("/admin").text
    assert "清理本机资料" in admin and "confirm_device_id" in admin
    assert "disabled = d.online" in admin and "confirmId" in admin
    assert "<script src=" not in admin and "cdn.tailwindcss.com" not in admin
