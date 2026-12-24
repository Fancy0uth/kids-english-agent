from datetime import date, datetime

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

from app.config import settings


class Base(DeclarativeBase):
    pass


class Record:
    id: Mapped[int] = mapped_column(primary_key=True)
    created_at: Mapped[datetime] = mapped_column(default=datetime.now)


class DeviceProfile(Record, Base):
    __tablename__ = "device_profile"
    __table_args__ = (
        CheckConstraint("english_level IN ('L1','L2','L3')"),
        CheckConstraint("daily_limit_minutes >= 0 AND used_seconds_today >= 0"),
    )

    device_id: Mapped[str] = mapped_column(String(128), unique=True)
    device_name: Mapped[str] = mapped_column(default="英语陪伴玩偶 01")
    child_nickname: Mapped[str] = mapped_column(default="乐乐")
    child_age: Mapped[int] = mapped_column(default=6)
    english_level: Mapped[str] = mapped_column(default="L1")
    realtime_model: Mapped[str | None]
    realtime_voice: Mapped[str | None] = mapped_column(default=lambda: settings.realtime_voice)
    custom_system_prompt: Mapped[str | None] = mapped_column(Text)
    daily_limit_minutes: Mapped[int] = mapped_column(default=30)
    curfew_start: Mapped[str | None] = mapped_column(default="21:30")
    curfew_end: Mapped[str | None] = mapped_column(default="07:00")
    used_seconds_today: Mapped[int] = mapped_column(default=0)
    last_reset_date: Mapped[date] = mapped_column(default=date.today)
    last_seen_at: Mapped[datetime | None]


class DeviceRecord(Record):
    device_id: Mapped[str] = mapped_column(ForeignKey("device_profile.device_id"), index=True)


class ChildMemory(DeviceRecord, Base):
    __tablename__ = "child_memory"
    __table_args__ = (CheckConstraint("category IN ('interest','life_event','personality')"),)

    category: Mapped[str]
    content: Mapped[str] = mapped_column(Text)
    follow_up_status: Mapped[str] = mapped_column(
        CheckConstraint("follow_up_status IN ('none','open','followed_up')"),
        default="none", server_default="none",
    )
    follow_up_hint: Mapped[str | None] = mapped_column(Text, default="", server_default="")


class SpeakingNote(DeviceRecord, Base):
    __tablename__ = "speaking_note"
    __table_args__ = (
        CheckConstraint("source IN ('llm_extracted','admin_assigned')"),
        CheckConstraint("mastery_level BETWEEN 0 AND 5"),
    )

    expression: Mapped[str]
    note: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(default="llm_extracted")
    mastery_level: Mapped[int] = mapped_column(default=0)
    next_review_at: Mapped[datetime | None]


class ConversationTurn(DeviceRecord, Base):
    __tablename__ = "conversation_turn"
    __table_args__ = (CheckConstraint("role IN ('child','agent')"),)

    role: Mapped[str]
    transcript: Mapped[str] = mapped_column(Text)
    duration_seconds: Mapped[float] = mapped_column(default=0)


class SafetyEvent(DeviceRecord, Base):
    __tablename__ = "safety_event"
    __table_args__ = (CheckConstraint(
        "event_type IN ('safety_input','safety_output','curfew','daily_limit','idle_timeout')"
    ),)

    event_type: Mapped[str]
    detail: Mapped[str] = mapped_column(Text)


class HighlightClip(DeviceRecord, Base):
    __tablename__ = "highlight_clip"
    __table_args__ = (
        UniqueConstraint("device_id", "clip_date"),
        CheckConstraint("score BETWEEN 0 AND 100"),
        CheckConstraint("duration_seconds BETWEEN 1.5 AND 15"),
        {"sqlite_autoincrement": True},  # Never reuse an expired audio URL.
    )

    clip_date: Mapped[date]
    file_path: Mapped[str]
    duration_seconds: Mapped[float]
    transcript: Mapped[str] = mapped_column(Text)
    parent_comment: Mapped[str]
    score: Mapped[int]
    score_reason: Mapped[str]
    updated_at: Mapped[datetime] = mapped_column(default=datetime.now, onupdate=datetime.now)
