"""Daily automated reservation link & platform-drift auditor (concurrent)."""

from __future__ import annotations

import re
import time
from concurrent.futures import ThreadPoolExecutor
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

TITLE_PATTERN = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


@dataclass(frozen=True)
class VenueAuditResult:
    venue_id: str
    venue_name: str
    platform: str
    booking_url: str
    ok: bool
    http_status: int | None
    issues: tuple[str, ...]


def _check_url_live(url: str, timeout: int = 6) -> tuple[int | None, str]:
    """Fetch booking URL with 1 retry on transient 5xx and return (status, final_url_or_title)."""
    # OpenTable often tarpits bare HTTP/1.1 requests; use a tight timeout so audits stay fast
    effective_timeout = 3.5 if "opentable.com/" in url else timeout
    for attempt in range(2):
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
            with urlopen(req, timeout=effective_timeout) as resp:
                status = int(resp.status)
                # Read lightweight head for SSR title validation on DoorDash Reservations
                snippet = resp.read(32_000).decode("utf-8", errors="replace") if "doordash.com/reservations/" in url else ""
                m = TITLE_PATTERN.search(snippet)
                title = re.sub(r"\s+", " ", m.group(1)).strip() if m else ""
                return status, title or str(resp.url)
        except HTTPError as exc:
            if exc.code >= 500 and attempt == 0:
                time.sleep(0.5)
                continue
            return int(exc.code), url
        except (URLError, OSError):
            return None, url
    return None, url


def _fetch_website_html(url: str, timeout: int = 6) -> str:
    req = Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"},
    )
    with urlopen(req, timeout=timeout) as resp:
        return resp.read(250_000).decode("utf-8", errors="replace")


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
        site_html: str | None = None
        if venue.website_url and url_checker is _check_url_live and html_fetcher is _fetch_website_html:
            # Fetch booking URL and official website concurrently to halve per-venue audit latency
            def _safe_site_html() -> str | None:
                try:
                    return html_fetcher(venue.website_url)
                except (HTTPError, URLError, OSError):
                    return None

            with ThreadPoolExecutor(max_workers=2) as pair_pool:
                f_url = pair_pool.submit(url_checker, booking_url)
                f_site = pair_pool.submit(_safe_site_html)
                http_status, meta_info = f_url.result()
                site_html = f_site.result()
        else:
            http_status, meta_info = url_checker(booking_url)
            if venue.website_url:
                try:
                    site_html = html_fetcher(venue.website_url)
                except (HTTPError, URLError, OSError):
                    site_html = None

        if http_status in (404, 410):
            issues.append(f"Dead reservation link (HTTP {http_status}): {booking_url}")
        elif http_status is not None and http_status >= 500:
            issues.append(f"Reservation platform server error (HTTP {http_status}): {booking_url}")
        elif venue.platform == "doordash" and http_status == 200 and meta_info and "not found" in meta_info.lower():
            issues.append(f"DoorDash venue page title indicates not found ({meta_info}): {booking_url}")

        # Optional platform-drift check against official restaurant website
        if site_html:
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
    max_workers: int = 12,
) -> dict[str, object]:
    t0 = time.monotonic()
    if check_live and len(venues) > 1:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(venues))) as pool:
            results = list(pool.map(lambda v: audit_venue_link(v, check_live=True), venues))
    else:
        results = [audit_venue_link(v, check_live=check_live) for v in venues]

    failed = [r for r in results if not r.ok]
    alert_channels: list[str] = []
    if failed and notify_on_issues:
        alert_channels = send_link_audit_alert(settings, failed, total_venues=len(results))

    return {
        "total_venues": len(results),
        "healthy": len(results) - len(failed),
        "issues_found": len(failed),
        "duration_seconds": round(time.monotonic() - t0, 2),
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
