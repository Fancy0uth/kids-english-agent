"""Device operations share the gateway's database, clock and live registry."""

from datetime import datetime, time, timedelta
from typing import Annotated, Literal

from anyio import CancelScope
from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from fastapi.encoders import jsonable_encoder
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, update
from sqlalchemy.dialects.sqlite import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.device_id import DEVICE_PATTERN, valid_device_id
from app.core.device_registry import DeviceBusy
from app.core.highlights import clip_path, clip_view, retention_start
from app.core.privacy import clear_history
from app.core.safety import high_risk
from app.db.models import ChildMemory, ConversationTurn, DeviceProfile, HighlightClip, SafetyEvent, SpeakingNote

router = APIRouter(tags=["admin"])
DeviceId = Annotated[str, Path(min_length=1, max_length=128, pattern=DEVICE_PATTERN)]
ClockTime = Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]
Override = Annotated[str, Field(max_length=128, pattern=r"^[a-zA-Z0-9_.:/-]+$")]


class AdminInput(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    @field_validator("*")
    @classmethod
    def safe_text(cls, value):
        if isinstance(value, str) and (high_risk(value) or "\x00" in value
                                       or not any(c.isprintable() and not c.isspace() for c in value)):
            raise ValueError("Unsafe text")
        return value


class ProfileUpdate(AdminInput):
    # Only explicitly supplied fields are written, including null to clear overrides.
    device_name: str = Field(default="英语陪伴玩偶 01", min_length=1, max_length=80)
    child_nickname: str = Field(default="乐乐", min_length=1, max_length=40)
    child_age: int = Field(default=6, ge=4, le=9)
    english_level: Literal["L1", "L2", "L3"] = "L1"
    realtime_model: Override | None = None
    realtime_voice: Override | None = None
    custom_system_prompt: str | None = Field(default=None, max_length=4000)
    daily_limit_minutes: int = Field(default=30, ge=0, le=1440)
    curfew_start: ClockTime | None = "21:30"
    curfew_end: ClockTime | None = "07:00"

    @field_validator("realtime_model", "realtime_voice", "custom_system_prompt",
                     "curfew_start", "curfew_end", mode="before")
    @classmethod
    def blank_to_default(cls, value):
        return None if isinstance(value, str) and not value.strip() else value


class PracticeNote(AdminInput):
    expression: str = Field(min_length=1, max_length=240)
    note: str = Field(min_length=1, max_length=240)


class ClearHistory(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    confirm_device_id: str = Field(min_length=1, max_length=128)


async def writing(device_id: DeviceId, request: Request):
    try:
        with request.app.state.registry.use_device(device_id):
            yield
    except DeviceBusy:
        raise HTTPException(409, "Device is busy") from None


async def database(request: Request, response: Response):
    response.headers["Cache-Control"] = "no-store"
    async with request.app.state.sessions() as db:
        yield db


DB = Annotated[AsyncSession, Depends(database)]


async def require_profile(device_id: DeviceId, db: DB) -> DeviceProfile:
    profile = await db.scalar(select(DeviceProfile).filter_by(device_id=device_id))
    if profile is None:
        raise HTTPException(404, "Device not found")
    return profile


Profile = Annotated[DeviceProfile, Depends(require_profile)]


def device_view(request: Request, profile: DeviceProfile) -> dict:
    state = request.app.state
    live = state.registry.get_online(profile.device_id)
    result = jsonable_encoder(profile)
    if profile.last_reset_date != state.now().date():
        result["used_seconds_today"] = 0
    return {
        **result, "online": live is not None, "state": live.state if live else "offline",
        "audio_format": live.audio_format if live else None,
        "session_id": live.session_id if live else None,
        "connected_at": live.connected_at if live else None,
        "last_heartbeat_at": live.last_heartbeat_at if live else None,
    }


@router.get("/experience")
async def experience(request: Request):
    return request.app.state.experience.snapshot()


@router.get("/overview")
async def overview(request: Request, db: DB):
    state = request.app.state
    config = state.config
    start = datetime.combine(state.now().date(), time.min)
    turns = select(func.count()).select_from(ConversationTurn).where(
        ConversationTurn.created_at >= start, ConversationTurn.created_at < start + timedelta(days=1)
    )
    registered, today, events = (await db.execute(select(
        select(func.count(DeviceProfile.id)).scalar_subquery(), turns.scalar_subquery(),
        select(func.count(SafetyEvent.id)).scalar_subquery(),
    ))).one()
    return {
        "registered_devices": registered, "online_devices": len(state.registry.list_online()),
        "today_turns": today, "safety_events_count": events,
        "mode": "mock" if config.mock_mode else "realtime",
        "default_model": config.realtime_model, "default_voice": config.realtime_voice,
        "idle_timeout_seconds": config.idle_timeout_seconds,
    }


@router.get("/devices")
async def devices(request: Request, db: DB):
    profiles = await db.scalars(select(DeviceProfile).order_by(DeviceProfile.id.desc()))
    return [device_view(request, profile) for profile in profiles]


@router.get("/devices/{device_id}")
async def detail(request: Request, profile: Profile, db: DB):
    async def latest(model, limit=None):
        query = select(model).filter_by(device_id=profile.device_id)
        return list(await db.scalars(query.order_by(model.created_at.desc(), model.id.desc()).limit(limit)))

    return {
        **device_view(request, profile), "memories": await latest(ChildMemory),
        "speaking_notes": await latest(SpeakingNote), "recent_turns": await latest(ConversationTurn, 30),
        "safety_events": await latest(SafetyEvent),
    }


@router.put("/devices/{device_id}", dependencies=[Depends(writing)])
async def save_device(device_id: DeviceId, body: ProfileUpdate, request: Request, db: DB):
    """Register a device or update only supplied fields. Never overwrite usage on registration."""
    if not valid_device_id(device_id):
        raise HTTPException(422, "Invalid device ID")
    state = request.app.state
    now = state.now()
    await db.execute(insert(DeviceProfile).values(
        device_id=device_id, realtime_voice=state.config.realtime_voice,
        last_reset_date=now.date(), created_at=now,
    ).on_conflict_do_nothing(index_elements=["device_id"]))
    profile = await require_profile(device_id, db)
    for name, value in body.model_dump(exclude_unset=True).items():
        setattr(profile, name, value)
    await db.commit()
    refreshed = await state.registry.refresh_device_session(device_id)
    await db.refresh(profile)
    return {**device_view(request, profile), "session_refreshed": refreshed}


@router.post("/devices/{device_id}/notes", dependencies=[Depends(writing)])
async def add_note(body: PracticeNote, request: Request, profile: Profile, db: DB):
    state = request.app.state
    now = state.now()
    note = SpeakingNote(device_id=profile.device_id, **body.model_dump(), source="admin_assigned",
                        mastery_level=0, next_review_at=now, created_at=now)
    db.add(note)
    await db.commit()
    refreshed = await state.registry.refresh_device_session(profile.device_id)
    return {**jsonable_encoder(note), "session_refreshed": refreshed}


@router.post("/devices/{device_id}/reset-usage", dependencies=[Depends(writing)])
async def reset_usage(request: Request, profile: Profile, db: DB):
    state = request.app.state
    live = state.registry.get_online(profile.device_id)
    if live:
        await live.bridge.reset_usage()
    else:
        await db.execute(update(DeviceProfile).where(DeviceProfile.id == profile.id).values(
            used_seconds_today=0, last_reset_date=state.now().date()))
        await db.commit()
    await db.refresh(profile)
    return device_view(request, profile)


@router.post("/devices/{device_id}/disconnect")
async def disconnect(request: Request, profile: Profile):
    disconnected = await request.app.state.registry.force_disconnect(profile.device_id)
    return {"device_id": profile.device_id, "disconnected": disconnected}


@router.post("/devices/{device_id}/clear-history")
async def reset_history(device_id: DeviceId, body: ClearHistory, request: Request, db: DB):
    state = request.app.state
    if body.confirm_device_id != device_id or not valid_device_id(device_id):
        raise HTTPException(422, "Confirm the exact device ID")
    try:
        with state.registry.use_device(device_id, exclusive=True), CancelScope(shield=True):
            profile = await require_profile(device_id, db)
            removed = await clear_history(db, state.config, profile)
            return {"device_id": device_id, "removed": removed}
    except DeviceBusy:
        raise HTTPException(409, "Disconnect the device and wait for pending writes") from None
    except (OSError, ValueError, RuntimeError):
        await db.rollback()
        raise HTTPException(503, "History reset incomplete. Check local storage and retry") from None


@router.delete("/devices/{device_id}", include_in_schema=False)
async def reject_deletion(profile: Profile):
    """Unknown IDs resolve to 404. This console doesn't delete registered devices."""
    raise HTTPException(405, "Device deletion is not supported", headers={"Allow": "GET, PUT"})


@router.get("/devices/{device_id}/highlights")
async def highlights(request: Request, profile: Profile, db: DB, limit: int = Query(30, ge=1, le=100)):
    cutoff = retention_start(request.app.state.config, request.app.state.now().date())
    rows = await db.scalars(select(HighlightClip).filter_by(device_id=profile.device_id)
                            .where(HighlightClip.clip_date >= cutoff)
                            .order_by(HighlightClip.clip_date.desc()).limit(limit))
    return [clip_view(request.app.state.config, clip) for clip in rows]


@router.get("/highlights/{clip_id}/audio", response_class=FileResponse)
async def highlight_audio(request: Request, clip_id: int, db: DB):
    if not 1 <= clip_id < 2**63:
        raise HTTPException(404, "Highlight not found")
    row = await db.get(HighlightClip, clip_id)
    if row and row.clip_date >= retention_start(request.app.state.config, request.app.state.now().date()):
        try:
            path = clip_path(request.app.state.config, row.device_id, row.clip_date)
            if str(path) == row.file_path and path.is_file():
                return FileResponse(path, media_type="audio/wav", headers={"Cache-Control": "no-store"})
        except (ValueError, OSError):
            pass
    raise HTTPException(404, "Highlight not found")
