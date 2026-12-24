"""Keep only the winning mono PCM16 excerpt per device and local calendar day."""

import asyncio
import hashlib
import io
import os
import re
import tempfile
import wave
from datetime import date, datetime
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.config import Settings
from app.core.device_id import valid_device_id
from app.core.memory_extractor import HighlightEval
from app.core.pcm import PCM_BYTES_PER_SECOND, excerpt
from app.core.safety import high_risk
from app.db.models import DeviceProfile, HighlightClip


def clip_path(config: Settings, device_id: str, day: date) -> Path:
    # Preserve simple names. Hash MACs, case variants and Windows reserved paths.
    plain = re.fullmatch(r"[a-z0-9][a-z0-9_.-]*", device_id) and not device_id.endswith(".")
    reserved = re.fullmatch(r"con|aux|prn|nul|com[0-9]|lpt[0-9]", device_id.split(".")[0])
    folder = device_id if plain and not reserved else "~" + hashlib.sha256(device_id.encode()).hexdigest()
    root = config.highlight_dir.resolve()
    path = root / folder / f"{day.isoformat()}.wav"
    if path.resolve() != path:
        raise ValueError("Unexpected highlight path redirect")
    return path


def audio_url(config: Settings, clip_id: int) -> str:
    return f"{config.public_base_url}/api/admin/highlights/{clip_id}/audio"


def clip_view(config: Settings, clip: HighlightClip) -> dict:
    return {
        "id": clip.id, "clip_date": clip.clip_date.isoformat(),
        "duration_seconds": clip.duration_seconds, "transcript": clip.transcript,
        "parent_comment": clip.parent_comment, "score": clip.score, "score_reason": clip.score_reason,
        "audio_url": audio_url(config, clip.id),
    }


def _wav(pcm: bytes) -> bytes:
    data = io.BytesIO()
    with wave.open(data, "wb") as out:
        out.setparams((1, 2, 16000, 0, "NONE", "not compressed"))
        out.writeframes(pcm)
    return data.getvalue()


def _replace(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = tempfile.NamedTemporaryFile(dir=path.parent, delete=False, prefix=".clip-", suffix=".tmp")
    name = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        os.replace(name, path)
    finally:
        name.unlink(missing_ok=True)


def _install(path: Path, pcm: bytes) -> bytes | None:
    previous = path.read_bytes() if path.exists() else None
    _replace(path, _wav(pcm))
    return previous


def _sweep(config: Settings, device_ids: list[str], cutoff: date) -> None:
    # Recover expired WAVs without rows after an interrupted process. Only inspect
    # canonical, registered device folders in the dedicated audio directory.
    for device_id in device_ids:
        folder = clip_path(config, device_id, cutoff).parent
        if not folder.is_dir():
            continue
        for path in folder.iterdir():
            if not path.is_file() or path.resolve() != path:
                continue
            if re.fullmatch(r"\.clip-[a-z0-9_]{8}\.tmp", path.name):
                path.unlink(missing_ok=True)
            elif re.fullmatch(r"\d{4}-\d{2}-\d{2}\.wav", path.name):
                try:
                    day = date.fromisoformat(path.stem)
                except ValueError:
                    continue
                if day < cutoff:
                    path.unlink(missing_ok=True)


def retention_start(config: Settings, today: date) -> date:
    return date.fromordinal(max(1, today.toordinal() - config.highlight_retention_days + 1))


async def purge_expired(sessions: async_sessionmaker, config: Settings, today: date, *,
                        startup: bool = False) -> None:
    cutoff = retention_start(config, today)
    async with sessions.begin() as db:
        for row in await db.scalars(select(HighlightClip).where(HighlightClip.clip_date < cutoff)):
            path = clip_path(config, row.device_id, row.clip_date)
            if row.file_path == str(path):
                await asyncio.to_thread(path.unlink, missing_ok=True)
            await db.delete(row)
        if startup and config.highlight_dir.is_dir():
            devices = list(await db.scalars(select(DeviceProfile.device_id)))
            await asyncio.to_thread(_sweep, config, devices, cutoff)


async def save_highlight(sessions: async_sessionmaker, config: Settings, device_id: str,
                         day: date, now: datetime, transcript: str, audio: bytes | bytearray,
                         evaluation: HighlightEval) -> dict | None:
    if (not evaluation.is_highlight or evaluation.score < 70 or not transcript.strip()
            or high_risk(transcript) or high_risk(evaluation.parent_comment)
            or high_risk(evaluation.score_reason) or not valid_device_id(device_id)
            or (now.date() - day).days >= config.highlight_retention_days):
        return None
    pcm = await asyncio.to_thread(excerpt, audio)
    if not pcm:
        return None
    path = clip_path(config, device_id, day)
    values = dict(file_path=str(path), duration_seconds=len(pcm) / PCM_BYTES_PER_SECOND,
                  transcript=transcript, score=evaluation.score, parent_comment=evaluation.parent_comment,
                  score_reason=evaluation.score_reason, updated_at=now)
    stmt = insert(HighlightClip).values(device_id=device_id, clip_date=day, created_at=now, **values)
    stmt = stmt.on_conflict_do_update(
        index_elements=["device_id", "clip_date"], set_=values, where=HighlightClip.score < evaluation.score,
    ).returning(HighlightClip)
    # SQLite owns the write lock through the comparison and atomic file swap.
    # No candidate file is created for a tie or a losing evaluation.
    installed = False
    try:
        async with sessions.begin() as db:
            row = await db.scalar(stmt)
            if row is None:
                return None
            result = clip_view(config, row)
            previous = await asyncio.to_thread(_install, path, pcm)
            installed = True
    except BaseException:
        if installed:
            if previous is None:
                await asyncio.to_thread(path.unlink, missing_ok=True)
            else:
                await asyncio.to_thread(_replace, path, previous)
        raise
    await purge_expired(sessions, config, now.date())
    return result
