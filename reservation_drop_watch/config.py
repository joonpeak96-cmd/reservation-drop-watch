"""Configuration and timezone-aware America/New_York helpers (zero-dependency stdlib)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_DB_PATH = Path("data/reservations.db")
DEFAULT_VENUES_PATH = Path("config/nyc_top_venues.json")
DEFAULT_REMINDER_MINUTES = (90, 20, 10)
DEFAULT_GRACE_SECONDS = 600
DEFAULT_EARLIEST_TIME = "18:00"
DEFAULT_LATEST_TIME = "21:00"
DEFAULT_PARTY_SIZES = (2, 4, 6)


class _FallbackAmericaNewYork(tzinfo):
    """Pure-stdlib US Eastern Time (EST/EDT) fallback when system tzdata is unavailable."""

    @staticmethod
    def _nth_sunday(year: int, month: int, nth: int) -> datetime:
        first = datetime(year, month, 1)
        offset = (6 - first.weekday()) % 7
        return first + timedelta(days=offset + (nth - 1) * 7)

    def _is_dst(self, dt: datetime | None) -> bool:
        if dt is None:
            return False
        naive = dt.replace(tzinfo=None)
        dst_start = self._nth_sunday(naive.year, 3, 2).replace(hour=2, minute=0)
        dst_end = self._nth_sunday(naive.year, 11, 1).replace(hour=2, minute=0)
        return dst_start <= naive < dst_end

    def utcoffset(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=-4 if self._is_dst(dt) else -5)

    def dst(self, dt: datetime | None) -> timedelta:
        return timedelta(hours=1 if self._is_dst(dt) else 0)

    def tzname(self, dt: datetime | None) -> str:
        return "EDT" if self._is_dst(dt) else "EST"


def get_ny_tz() -> tzinfo:
    """Return America/New_York tzinfo using zoneinfo with a zero-dependency fallback."""
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return _FallbackAmericaNewYork()


NY_TZ: tzinfo = get_ny_tz()


def parse_reminder_minutes(raw: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        mins = int(cleaned)
        if mins >= 0:
            values.append(mins)
    unique_sorted = sorted(set(values), reverse=True)
    return tuple(unique_sorted) if unique_sorted else DEFAULT_REMINDER_MINUTES


def parse_party_sizes(raw: str) -> tuple[int, ...]:
    values: list[int] = []
    for part in (raw or "").split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        size = int(cleaned)
        if size >= 1:
            values.append(size)
    unique_sorted = sorted(set(values))
    return tuple(unique_sorted) if unique_sorted else DEFAULT_PARTY_SIZES


@dataclass(frozen=True)
class Settings:
    db_path: Path
    venues_path: Path
    reminder_minutes: tuple[int, ...]
    reminder_grace_seconds: int
    earliest_time: str
    latest_time: str
    party_sizes: tuple[int, ...]
    discord_webhook_url: str
    discord_bot_token: str
    discord_channel_id: str
    discord_allowed_user_ids: tuple[str, ...]
    email_address: str
    imap_password: str
    alert_email_to: str
    imap_host: str
    imap_port: int
    smtp_host: str
    smtp_port: int
    imap_lookback_hours: int

    @classmethod
    def from_env(
        cls,
        db_path: Path | None = None,
        venues_path: Path | None = None,
    ) -> "Settings":
        email_address = os.getenv("EMAIL_ADDRESS", "").strip()
        alert_email_to = os.getenv("ALERT_EMAIL_TO", "").strip() or email_address
        reminder_raw = os.getenv("RES_REMINDER_MINUTES", "90,20,10")
        grace_raw = os.getenv("RES_REMINDER_GRACE_SECONDS", str(DEFAULT_GRACE_SECONDS))
        earliest_time = os.getenv("RES_EARLIEST_TIME", DEFAULT_EARLIEST_TIME).strip() or DEFAULT_EARLIEST_TIME
        latest_time = os.getenv("RES_LATEST_TIME", DEFAULT_LATEST_TIME).strip() or DEFAULT_LATEST_TIME
        party_sizes_raw = os.getenv("RES_PARTY_SIZES", "2,4,6")

        allowed_users_raw = os.getenv("DISCORD_ALLOWED_USER_IDS", "")
        allowed_users = tuple(u.strip() for u in allowed_users_raw.split(",") if u.strip())

        return cls(
            db_path=db_path or Path(os.getenv("RES_DB_PATH", str(DEFAULT_DB_PATH))),
            venues_path=venues_path or Path(os.getenv("RES_VENUES_PATH", str(DEFAULT_VENUES_PATH))),
            reminder_minutes=parse_reminder_minutes(reminder_raw),
            reminder_grace_seconds=max(0, int(grace_raw)),
            earliest_time=earliest_time,
            latest_time=latest_time,
            party_sizes=parse_party_sizes(party_sizes_raw),
            discord_webhook_url=os.getenv("RES_DISCORD_WEBHOOK_URL", "").strip(),
            discord_bot_token=os.getenv("DISCORD_BOT_TOKEN", "").strip(),
            discord_channel_id=os.getenv("RES_DISCORD_CHANNEL_ID", "").strip(),
            discord_allowed_user_ids=allowed_users,
            email_address=email_address,
            imap_password=os.getenv("IMAP_PASSWORD", "").strip(),
            alert_email_to=alert_email_to,
            imap_host=os.getenv("IMAP_HOST", "imap.gmail.com").strip(),
            imap_port=int(os.getenv("IMAP_PORT", "993")),
            smtp_host=os.getenv("SMTP_HOST", "smtp.gmail.com").strip(),
            smtp_port=int(os.getenv("SMTP_PORT", "465")),
            imap_lookback_hours=int(os.getenv("IMAP_LOOKBACK_HOURS", "24")),
        )


def now_et(now_utc: datetime | None = None) -> datetime:
    base = now_utc or datetime.now(timezone.utc)
    if base.tzinfo is None:
        base = base.replace(tzinfo=timezone.utc)
    return base.astimezone(NY_TZ)
