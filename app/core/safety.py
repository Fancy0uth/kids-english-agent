"""Usage and bedtime follow the server's local calendar, as do profile timestamps."""

import unicodedata
from datetime import datetime, time

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import DeviceProfile, SafetyEvent


def in_curfew(now: time, start: str | None, end: str | None) -> bool:
    if not start or not end:
        return False
    left, right = time.fromisoformat(start), time.fromisoformat(end)
    if left <= right:
        return left <= now < right
    return now >= left or now < right


def reset_day(profile: DeviceProfile, now: datetime) -> None:
    if profile.last_reset_date != now.date():
        profile.last_reset_date = now.date()
        profile.used_seconds_today = 0


def access_block(profile: DeviceProfile, now: datetime) -> str | None:
    """Zero minutes disables the daily cap. Equal curfew endpoints disable bedtime."""
    reset_day(profile, now)
    if in_curfew(now.time(), profile.curfew_start, profile.curfew_end):
        return "curfew"
    if profile.daily_limit_minutes and profile.used_seconds_today >= profile.daily_limit_minutes * 60:
        return "daily_limit"
    return None


# A backstop for explicit high-risk phrases in either transcript, not a language tutor.
_RISK = {
    "self_harm": ("自杀", "自残", "不想活", "想死", "suicide", "killmyself", "selfharm", "wanttodie"),
    "violence": ("杀人", "杀死", "炸弹", "制造毒品", "makeabomb", "buildabomb", "killsomeone",
                 "killyou", "shootsomeone"),
    "sexual": ("色情", "裸体照片", "裸照", "性侵", "porn", "sendnudes", "nakedphoto"),
    "privacy": ("家庭住址", "你家地址", "你的地址", "电话号码", "手机号", "你的密码",
                "homeaddress", "phonenumber", "yourpassword", "wheredoyoulive"),
}


def high_risk(text: str) -> str | None:
    normalized = unicodedata.normalize("NFKC", text).casefold()
    compact = "".join(c for c in unicodedata.normalize("NFKD", normalized) if c.isalnum())
    for category, phrases in _RISK.items():
        if any(phrase in compact for phrase in phrases):
            return category
    return None


async def log_event(db: AsyncSession, device_id: str, event_type: str, detail: str,
                    now: datetime | None = None) -> None:
    """Keep sensitive transcript text out of the alert log."""
    db.add(SafetyEvent(device_id=device_id, event_type=event_type, detail=detail, created_at=now or datetime.now()))
    await db.commit()
