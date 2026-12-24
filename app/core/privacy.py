"""Offline-device history reset. Keep enrollment and the anti-overuse policy."""

import asyncio
import re
from datetime import date
from pathlib import Path

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import Settings
from app.core.highlights import clip_path
from app.db.models import ChildMemory, ConversationTurn, DeviceProfile, HighlightClip, SafetyEvent, SpeakingNote


def _remove_local_audio(config: Settings, device_id: str, stored: list[tuple[date, str]]) -> int:
    """Only the device's canonical dated WAVs and our private temporary files."""
    folder = clip_path(config, device_id, date.min).parent
    for day, name in stored:
        if str(clip_path(config, device_id, day)) != name:
            raise ValueError("Unexpected audio path")
    if not folder.exists():
        return 0
    selected: list[Path] = []
    for path in folder.iterdir():
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}\.wav", path.name):
            try:
                date.fromisoformat(path.stem)
            except ValueError:
                continue
        elif not re.fullmatch(r"\.clip-[a-z0-9_]{8}\.tmp", path.name):
            continue
        if path.resolve() != path or not path.is_file():
            raise ValueError("Unexpected audio file")
        selected.append(path)
    for path in selected:
        path.unlink(missing_ok=True)
    return len(selected)


async def clear_history(db: AsyncSession, config: Settings, profile: DeviceProfile) -> dict[str, int]:
    """Caller holds the registry's exclusive reservation until commit or rollback.

    Files go first. On an I/O failure the transaction rolls back, so the operator
    can repair permissions and retry. Missing files are safe on a retry.
    """
    key = profile.device_id
    rows = await db.execute(select(HighlightClip.clip_date, HighlightClip.file_path)
                            .where(HighlightClip.device_id == key))
    removed = {"audio_files": await asyncio.to_thread(_remove_local_audio, config, key, [(day, path) for day, path in rows])}
    for model in (HighlightClip, ConversationTurn, ChildMemory, SpeakingNote, SafetyEvent):
        result = await db.execute(delete(model).where(model.device_id == key))
        removed[model.__tablename__] = result.rowcount
    profile.device_name = "英语陪伴玩偶 01"
    profile.child_nickname = "乐乐"
    profile.child_age = 6
    profile.english_level = "L1"
    profile.realtime_model = profile.realtime_voice = None
    profile.custom_system_prompt = profile.last_seen_at = None
    await db.commit()
    return removed
