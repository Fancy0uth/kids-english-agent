"""Audio selection, atomic updates, retrieval, privacy and expiry."""

import asyncio
import io
import wave
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from tests.local_client import LoopbackClient
from sqlalchemy import select

from app.config import Settings
from app.core import highlights, webhooks
from app.core.highlights import save_highlight
from app.core.pcm import excerpt
from app.core.memory_extractor import HighlightEval
from app.db.models import HighlightClip
from app.main import create_app

NOW = datetime(2026, 6, 15, 14)
ID = "toy-001"
DEVICE = "/api/admin/devices/" + ID
LIST = DEVICE + "/highlights"
PCM = b"\x01\x10" * 24000


@pytest.fixture
def app(tmp_path):
    config = Settings(_env_file=None, mock_mode=True, idle_timeout_seconds=5,
                      database_url=f"sqlite+aiosqlite:///{tmp_path.as_posix()}/clips.db")
    return create_app(config, now=lambda: NOW)


@pytest.fixture
def client(app):
    with LoopbackClient(app) as test:
        assert test.put(DEVICE, json={}).is_success
        yield test


def evaluation(score, eligible=True):
    return HighlightEval(is_highlight=eligible, score=score, score_reason=f"reason {score}",
                         parent_comment="孩子独立说出了自己的喜好。")


def save(client, score=70, *, when=NOW, audio=PCM, eligible=True, name=ID):
    state = client.app.state
    return client.portal.call(save_highlight, state.sessions, state.config, name, when.date(),
                              when, f"phrase {score}", audio, evaluation(score, eligible))


def wav_pcm(data):
    with wave.open(io.BytesIO(data), "rb") as stream:
        assert (stream.getnchannels(), stream.getsampwidth(), stream.getframerate()) == (1, 2, 16000)
        return stream.readframes(stream.getnframes())


@pytest.mark.parametrize("size,expected", [(0, 0), (23999, 0), (24000, 24000),
                                             (24001, 24001), (240000, 240000), (250000, 240000)])
def test_trim_and_duration(size, expected):
    quiet = b"\x05\x00" * 1600
    speech = b"\x01\x20" * size
    assert excerpt(quiet + speech + quiet) == speech[:expected * 2]
    assert excerpt(bytes(640000)) == b""


@pytest.mark.parametrize("score,eligible,audio", [(69, True, PCM), (95, False, PCM),
                                                   (85, True, PCM[:-2]), (90, True, bytes(64000))])
def test_rejected_never_writes(client, score, eligible, audio):
    assert save(client, score, eligible=eligible, audio=audio) is None
    assert not client.app.state.config.highlight_dir.exists()
    assert client.get(LIST).json() == []


def test_upsert_range_and_missing_audio(client):
    first = save(client)
    assert set(first) == {"id", "clip_date", "duration_seconds", "transcript", "parent_comment",
                          "score", "score_reason", "audio_url"}
    assert first["duration_seconds"] == 1.5
    assert client.get(LIST).json() == [first]
    url = first["audio_url"]
    response = client.get(url)
    assert response.headers["content-type"] == "audio/wav"
    assert response.headers["cache-control"] == "no-store"
    assert wav_pcm(response.content) == PCM
    partial = client.get(url, headers={"Range": "bytes=44-55"})
    assert partial.status_code == 206 and partial.content == PCM[:12]
    assert partial.headers["cache-control"] == "no-store"
    replacement = b"\x01\x30" * 40000
    better = save(client, 90, audio=replacement)
    assert better["id"] == first["id"] and better["audio_url"] == url
    assert better["duration_seconds"] == 2.5 and better["score_reason"] == "reason 90"
    assert save(client, 90) is None and save(client, 89) is None
    assert wav_pcm(client.get(url).content) == replacement
    assert client.get(LIST).json() == [better]
    path = client.app.state.config.highlight_dir / ID / "2026-06-15.wav"
    assert path.exists() and list(path.parent.iterdir()) == [path]
    path.unlink()
    assert client.get(url).status_code == 404
    assert client.get("/api/admin/highlights/99999/audio").status_code == 404
    assert client.get(f"/api/admin/highlights/{2**64}/audio").status_code == 404


def test_public_url_and_scoped_list(client):
    assert client.get("/api/admin/devices/unknown/highlights").status_code == 404
    assert client.get(LIST + "?limit=0").status_code == 422
    assert client.get(LIST + "?limit=101").status_code == 422
    client.app.state.config.public_base_url = "https://example.test/parent"
    yesterday = save(client, 75, when=NOW - timedelta(days=1))
    today = save(client, 71)
    assert today["audio_url"].startswith("https://example.test/parent/api/admin/")
    assert client.get(LIST).json() == [today, yesterday]
    assert client.get(LIST + "?limit=1").json() == [today]
    for other in ("AA:BB:CC:DD:EE:FF", "TOY-001", "aux", "中文设备"):
        other_url = "/api/admin/devices/" + other
        assert client.put(other_url, json={}).is_success
        result = save(client, name=other)
        assert client.get(other_url + "/highlights").json() == [result]
    assert len(list(client.app.state.config.highlight_dir.rglob("*.wav"))) == 6
    assert client.get(LIST).json() == [today, yesterday]


def test_expiry_on_write_and_startup(app):
    with LoopbackClient(app) as client:
        client.put(DEVICE, json={})
        old = save(client, when=NOW - timedelta(days=31))
        boundary = save(client, when=NOW - timedelta(days=30))
        keep = save(client, when=NOW - timedelta(days=29))
        # The service clock is NOW even though these writes simulated earlier dates.
        # Access must expire even on an idle server before its next physical sweep.
        assert client.get(old["audio_url"]).status_code == 404
        assert client.get(boundary["audio_url"]).status_code == 404
        assert client.get(LIST).json() == [keep]
        today = save(client)
        assert client.get(old["audio_url"]).status_code == 404
        assert client.get(boundary["audio_url"]).status_code == 404
        assert client.get(LIST).json() == [today, keep]
        directory = app.state.config.highlight_dir
        assert len(list(directory.rglob("*.wav"))) == 2
        app.state.config.highlight_retention_days = 1
    with LoopbackClient(app) as client:
        assert client.get(keep["audio_url"]).status_code == 404
        assert client.get(LIST).json() == [today]
        assert len(list(directory.rglob("*.wav"))) == 1


def test_atomic_rollback_and_concurrent_winner(client, monkeypatch):
    state = client.app.state
    first = save(client)
    with monkeypatch.context() as patch:
        def broken(*args):
            raise OSError("disk failure")
        patch.setattr(highlights.os, "replace", broken)
        with pytest.raises(OSError):
            save(client, 95, audio=PCM * 2)
    assert client.get(LIST).json() == [first]
    assert wav_pcm(client.get(first["audio_url"]).content) == PCM
    assert not list(state.config.highlight_dir.rglob("*.tmp"))

    async def race():
        await asyncio.gather(*(save_highlight(state.sessions, state.config, ID, NOW.date(), NOW,
                                               str(score), bytes([score, 4]) * 24000, evaluation(score))
                               for score in (80, 99, 90, 98)))

    client.portal.call(race)
    best, = client.get(LIST).json()
    assert best["id"] == first["id"] and best["score"] == 99
    assert wav_pcm(client.get(best["audio_url"]).content) == bytes([99, 4]) * 24000


def test_untrusted_database_path_is_never_served_or_removed(client, tmp_path):
    state = client.app.state
    other = tmp_path / "private.wav"
    other.write_bytes(b"private")
    clip = save(client, when=NOW - timedelta(days=40))

    async def corrupt():
        async with state.sessions.begin() as db:
            row = await db.scalar(select(HighlightClip))
            row.file_path = str(other)

    client.portal.call(corrupt)
    assert client.get(clip["audio_url"]).status_code == 404
    save(client)
    assert other.read_bytes() == b"private"


def test_mock_cli_length_device_to_player_and_webhook(client, monkeypatch):
    state = client.app.state
    state.config.webhook_url = "https://example.test/hook"
    notice = AsyncMock()
    monkeypatch.setattr(webhooks, "deliver", notice)
    with client.websocket_connect("/ws/device") as ws:
        ws.send_json({"type": "hello", "version": 1, "transport": "websocket",
                      "device_id": ID, "audio_params": {"format": "pcm"}})
        assert ws.receive_json()["type"] == "hello"
        bridge = state.registry.get_online(ID).bridge
        for _ in range(2):
            ws.send_json({"type": "listen", "state": "start"})
            for _ in range(30):
                ws.send_bytes(b"\x00\x10" * 960)
            ws.send_json({"type": "listen", "state": "stop"})
            while True:
                frame = ws.receive()
                assert frame["type"] == "websocket.send"
                if '"stop"' in frame.get("text", ""):
                    break
            ws.send_json({"type": "ping"})
            assert ws.receive_json()["type"] == "pong"
            client.portal.call(bridge.wait_for_background)
    row, = client.get(LIST).json()
    assert row["duration_seconds"] == 1.8 and row["transcript"] == "I like music."
    assert wav_pcm(client.get(row["audio_url"]).content) == b"\x00\x10" * 28800
    notice.assert_awaited_once_with(state.config, "highlight_created", ID, row, NOW)
    page = client.get("/admin").text
    assert "每日高光英语原声" in page and "<audio controls" in page
    assert "/highlights?limit=30" in page and "audio.src = clip.audio_url" in page
    assert "innerHTML" not in page


def test_startup_sweeps_only_own_expired_or_interrupted_files(app):
    with LoopbackClient(app) as client:
        client.put(DEVICE, json={})
        folder = app.state.config.highlight_dir / ID
        folder.mkdir(parents=True)
        for name in ("2020-01-15.wav", ".clip-0123abcd.tmp", "2026-06-15.wav", "record.wav", "other.tmp"):
            (folder / name).write_bytes(b"test")
    with LoopbackClient(app):
        assert {p.name for p in folder.iterdir()} == {"2026-06-15.wav", "record.wav", "other.tmp"}
