"""Venue release-rule calculations and pre-filled 1-tap booking deep links."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlencode

from .config import NY_TZ


@dataclass(frozen=True)
class VenueRule:
    venue_id: str
    name: str
    neighborhood: str
    platform: str
    slug: str
    rule_type: str
    release_hour: int
    release_minute: int
    days_in_advance: int = 0
    release_day_of_month: int = 1
    months_ahead: int = 1
    aliases: tuple[str, ...] = ()
    booking_url: str = ""
    priority: str = "normal"
    website_url: str = ""

    @property
    def is_top_priority(self) -> bool:
        return self.priority.lower() == "top"

    def describe_rule(self) -> str:
        hour_12 = self.release_hour % 12 or 12
        ampm = "AM" if self.release_hour < 12 else "PM"
        time_str = f"{hour_12}:{self.release_minute:02d} {ampm} ET"
        if self.rule_type == "rolling_days":
            return f"{self.days_in_advance}d rolling @ {time_str}"
        if self.rule_type == "semi_monthly":
            return f"1st & 15th of month @ {time_str}"
        return f"{self.release_day_of_month}st of prior month @ {time_str}"


def load_venues(venues_path: Path) -> list[VenueRule]:
    raw = json.loads(Path(venues_path).read_text(encoding="utf-8"))
    venues: list[VenueRule] = []
    for item in raw.get("venues", []):
        venues.append(
            VenueRule(
                venue_id=str(item["venue_id"]).strip(),
                name=str(item["name"]).strip(),
                neighborhood=str(item.get("neighborhood", "")).strip(),
                platform=str(item["platform"]).strip().lower(),
                slug=str(item["slug"]).strip(),
                rule_type=str(item["rule_type"]).strip().lower(),
                release_hour=int(item["release_hour"]),
                release_minute=int(item.get("release_minute", 0)),
                days_in_advance=int(item.get("days_in_advance", 0)),
                release_day_of_month=int(item.get("release_day_of_month", 1)),
                months_ahead=int(item.get("months_ahead", 1)),
                aliases=tuple(str(a).strip().lower() for a in item.get("aliases", [])),
                booking_url=str(item.get("booking_url", "")).strip(),
                priority=str(item.get("priority", "normal")).strip().lower(),
                website_url=str(item.get("website_url", "")).strip(),
            )
        )
    return venues


def compute_drop_datetime_et(venue: VenueRule, dining_date: date) -> datetime:
    """Compute timezone-aware America/New_York drop datetime for a dining date."""
    if venue.rule_type == "rolling_days":
        drop_day = dining_date - timedelta(days=venue.days_in_advance)
    elif venue.rule_type == "semi_monthly":
        # 1st of month releases days 1-15; 15th of month releases days 16-end of month
        drop_day = date(dining_date.year, dining_date.month, 1 if dining_date.day <= 15 else 15)
    elif venue.rule_type == "monthly_day":
        year = dining_date.year
        month = dining_date.month - venue.months_ahead
        while month <= 0:
            month += 12
            year -= 1
        drop_day = date(year, month, venue.release_day_of_month)
    else:
        raise ValueError(f"Unsupported rule_type: {venue.rule_type!r}")

    return datetime(
        drop_day.year,
        drop_day.month,
        drop_day.day,
        venue.release_hour,
        venue.release_minute,
        0,
        tzinfo=NY_TZ,
    )


def compute_drop_datetime_utc(venue: VenueRule, dining_date: date) -> datetime:
    return compute_drop_datetime_et(venue, dining_date).astimezone(timezone.utc)


def build_booking_deep_link(
    venue: VenueRule,
    dining_date: date,
    party_size: int = 2,
    earliest_time: str = "18:00",
) -> str:
    """Build a direct pre-filled 1-tap booking URL on Resy, OpenTable, SevenRooms, DoorDash, or Tock."""
    date_str = dining_date.isoformat()
    platform = venue.platform.lower()
    if platform == "resy":
        query = urlencode({"date": date_str, "seats": party_size})
        return f"https://resy.com/cities/new-york-ny/venues/{venue.slug}?{query}"
    if platform == "tock":
        query = urlencode({"date": date_str, "size": party_size, "time": earliest_time})
        return f"https://www.exploretock.com/{venue.slug}/search?{query}"
    if platform == "opentable":
        query = urlencode({"covers": party_size, "dateTime": f"{date_str}T{earliest_time}"})
        return f"https://www.opentable.com/r/{venue.slug}?{query}"
    if platform == "sevenrooms":
        query = urlencode({"date": date_str, "party_size": party_size, "start_time": earliest_time})
        return f"https://www.sevenrooms.com/explore/{venue.slug}/reservations/create/search/?{query}"
    if platform == "doordash":
        if venue.booking_url:
            return venue.booking_url
        query = urlencode({"party_size": party_size, "date": date_str, "time": earliest_time})
        return f"https://www.doordash.com/reservations/r/{venue.slug}?{query}"
    raise ValueError(f"Unsupported platform: {venue.platform!r}")


def build_party_deep_links(
    venue: VenueRule,
    dining_date: date,
    party_sizes: tuple[int, ...] = (2, 4, 6),
    earliest_time: str = "18:00",
) -> dict[int, str]:
    """Build pre-filled 1-tap booking URLs for each requested party size (e.g. 2, 4, 6 guests)."""
    return {
        size: build_booking_deep_link(
            venue=venue,
            dining_date=dining_date,
            party_size=size,
            earliest_time=earliest_time,
        )
        for size in party_sizes
    }
