"""Daily automated reservation link & platform-drift auditor."""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, timedelta
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import Settings
from .notifier import send_link_audit_alert
from .venues import VenueRule, build_booking_deep_link

ALLOWED_PLATFORM_HOSTS: tuple[str, ...] = (
    "resy.com/",
    "opentable.com/",
    "exploretock.com/",
    "sevenrooms.com/",
    "doordash.com/reservations/",
)

PLATFORM_EMBED_PATTERNS: dict[str, re.Pattern[str]] = {
    "resy": re.compile(r"(resy\.com/cities/|widgets\.resy\.com)", re.IGNORECASE),
    "opentable": re.compile(r"opentable\.com/r/", re.IGNORECASE),
    "tock": re.compile(r"exploretock\.com/", re.IGNORECASE),
    "sevenrooms": re.compile(r"sevenrooms\.com/explore/", re.IGNORECASE),
    "doordash": re.compile(r"doordash\.com/reservations/", re.IGNORECASE),
}


@dataclass(frozen=True)
class VenueAuditResult:
    venue_id: str
    venue_name: str
    platform: str
    booking_url: str
    ok: bool
    http_status: int | None
    issues: tuple[str, ...]


def _check_url_live(url: str, timeout: int = 12) -> tuple[int | None, str]:
    req = Request(
        url,
        headers={
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
            ),
            "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
        },
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return int(resp.status), str(resp.url)
    except HTTPError as exc:
        return int(exc.code), url
    except (URLError, OSError):
        return None, url


def _fetch_website_html(url: str, timeout: int = 10) -> str:
    req = Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    with urlopen(req, timeout=timeout) as resp:
        return resp.read(200_000).decode("utf-8", errors="replace")


def audit_venue_link(
    venue: VenueRule,
    target_date: date | None = None,
    check_live: bool = True,
    url_checker=_check_url_live,
    html_fetcher=_fetch_website_html,
) -> VenueAuditResult:
    """Verify a venue's booking link points directly to a reservation platform and is healthy."""
    sample_date = target_date or (date.today() + timedelta(days=7))
    booking_url = build_booking_deep_link(venue, sample_date, party_size=2, earliest_time="18:00")
    issues: list[str] = []
    http_status: int | None = None

    if not any(host in booking_url for host in ALLOWED_PLATFORM_HOSTS):
        issues.append(f"Booking URL does not point to an approved reservation platform: {booking_url}")

    if check_live:
        http_status, _final_url = url_checker(booking_url)
        if http_status in (404, 410):
            issues.append(f"Dead reservation link (HTTP {http_status}): {booking_url}")
        elif http_status is not None and http_status >= 500:
            issues.append(f"Reservation platform server error (HTTP {http_status}): {booking_url}")

        # Optional platform-drift check against official restaurant website
        if venue.website_url:
            try:
                site_html = html_fetcher(venue.website_url)
                detected_platforms = [
                    plat for plat, pat in PLATFORM_EMBED_PATTERNS.items() if pat.search(site_html)
                ]
                if detected_platforms and venue.platform not in detected_platforms:
                    # DoorDash Reservations uses SevenRooms backend, so sevenrooms + doordash are compatible
                    if not (venue.platform == "doordash" and "sevenrooms" in detected_platforms):
                        issues.append(
                            f"Possible platform switch on {venue.website_url}: "
                            f"configured={venue.platform}, detected={detected_platforms}"
                        )
            except (HTTPError, URLError, OSError):
                # Website unreachable/blocked shouldn't fail the booking-link audit by itself
                pass

    return VenueAuditResult(
        venue_id=venue.venue_id,
        venue_name=venue.name,
        platform=venue.platform,
        booking_url=booking_url,
        ok=len(issues) == 0,
        http_status=http_status,
        issues=tuple(issues),
    )


def run_daily_link_audit(
    settings: Settings,
    venues: list[VenueRule],
    check_live: bool = True,
    notify_on_issues: bool = True,
) -> dict[str, object]:
    results = [audit_venue_link(v, check_live=check_live) for v in venues]
    failed = [r for r in results if not r.ok]
    alert_channels: list[str] = []
    if failed and notify_on_issues:
        alert_channels = send_link_audit_alert(settings, failed, total_venues=len(results))

    return {
        "total_venues": len(results),
        "healthy": len(results) - len(failed),
        "issues_found": len(failed),
        "alert_channels": alert_channels,
        "failures": [
            {
                "venue_id": r.venue_id,
                "venue_name": r.venue_name,
                "platform": r.platform,
                "booking_url": r.booking_url,
                "http_status": r.http_status,
                "issues": list(r.issues),
            }
            for r in failed
        ],
    }
