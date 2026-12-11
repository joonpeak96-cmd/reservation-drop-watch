"""Read-only Gmail IMAP relay for official Resy, OpenTable, and Tock Notify emails."""

from __future__ import annotations

import email
import imaplib
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from email.header import decode_header
from email.message import Message
from urllib.parse import urlparse

from .config import Settings
from .db import ReservationStore
from .notifier import send_notify_relay_alert
from .venues import VenueRule, build_booking_deep_link, build_party_deep_links

PLATFORM_SENDER_DOMAINS: dict[str, tuple[str, ...]] = {
    "resy": ("resy.com",),
    "opentable": ("opentable.com",),
    "tock": ("exploretock.com", "tockhq.com"),
    "doordash": ("doordash.com", "sevenrooms.com", "the86.nyc", "thecornerstoresoho.com"),
    "sevenrooms": ("sevenrooms.com",),
}

NOTIFY_KEYWORDS = re.compile(
    r"\b(notify|table\s+is\s+available|tables?\s+available|spots?\s+available|"
    r"just\s+opened|cancellation|waitlist|reservation\s+available|book\s+now|"
    r"available\s+for\s+you|open\s+table\s+alert)\b",
    re.IGNORECASE,
)

URL_PATTERN = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)
ISO_DATE_PATTERN = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
MONTH_DAY_PATTERN = re.compile(
    r"\b(Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|"
    r"Jul(?:y)?|Aug(?:ust)?|Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
    r"\.?\s+(\d{1,2})(?:st|nd|rd|th)?(?:,\s*(20\d{2}))?\b",
    re.IGNORECASE,
)

MONTH_MAP = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}

TIME_12H_PATTERN = re.compile(r"\b(1[0-2]|0?[1-9])(?::([0-5]\d))?\s*(am|pm)\b", re.IGNORECASE)
TIME_24H_PATTERN = re.compile(r"\b([01]?\d|2[0-3]):([0-5]\d)\b")


def _hhmm_to_minutes(hhmm: str) -> int:
    h, m = hhmm.strip().split(":", 1)
    return int(h) * 60 + int(m)


def _extract_times_minutes(text: str) -> list[int]:
    """Extract explicit dining times from Notify email text as minutes since midnight."""
    # Strip URLs first so query params like dateTime=... don't pollute time detection
    cleaned = URL_PATTERN.sub(" ", text or "")
    times: list[int] = []
    for hour_s, min_s, ampm in TIME_12H_PATTERN.findall(cleaned):
        hour = int(hour_s) % 12
        if ampm.lower() == "pm":
            hour += 12
        minute = int(min_s) if min_s else 0
        times.append(hour * 60 + minute)
    if not times:
        for hour_s, min_s in TIME_24H_PATTERN.findall(cleaned):
            hour = int(hour_s)
            minute = int(min_s)
            if 10 <= hour <= 23:
                times.append(hour * 60 + minute)
    return times


def _is_within_time_window(text: str, earliest_time: str = "18:00", latest_time: str = "21:00") -> bool:
    """Return True if no explicit time is listed, or at least one listed time is within [earliest, latest]."""
    times = _extract_times_minutes(text)
    if not times:
        return True
    lo = _hhmm_to_minutes(earliest_time)
    hi = _hhmm_to_minutes(latest_time)
    return any(lo <= t <= hi for t in times)


@dataclass(frozen=True)
class ParsedNotifyEmail:
    message_id: str
    platform: str
    venue: VenueRule
    dining_date: str
    sender: str
    subject: str
    deep_link: str
    snippet: str


def _decode_header_str(value: str | None) -> str:
    if not value:
        return ""
    parts: list[str] = []
    for chunk, charset in decode_header(value):
        if isinstance(chunk, bytes):
            parts.append(chunk.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(str(chunk))
    return "".join(parts).strip()


def _extract_domain(raw: str) -> str:
    val = (raw or "").strip().lower()
    if "@" in val and "://" not in val:
        # Handle "Resy Notify <notify@resy.com>"
        m = re.search(r"@([a-z0-9.-]+)", val)
        domain = m.group(1) if m else ""
    else:
        parsed = urlparse(val if "://" in val else f"https://{val}")
        domain = (parsed.hostname or "").lower()
    if domain.startswith("www."):
        domain = domain[4:]
    return domain


def _extract_text(msg: Message) -> str:
    if msg.is_multipart():
        chunks: list[str] = []
        for part in msg.walk():
            ctype = part.get_content_type()
            disp = str(part.get("Content-Disposition") or "")
            if "attachment" in disp.lower():
                continue
            if ctype in ("text/plain", "text/html"):
                payload = part.get_payload(decode=True)
                if payload:
                    text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
                    if ctype == "text/html":
                        text = re.sub(r"<[^>]+>", " ", text)
                    chunks.append(text)
        return "\n".join(chunks)
    payload = msg.get_payload(decode=True)
    if payload:
        return payload.decode(msg.get_content_charset() or "utf-8", errors="replace")
    return ""


def detect_platform_from_sender(sender: str) -> str | None:
    domain = _extract_domain(sender)
    if not domain:
        return None
    for platform, domains in PLATFORM_SENDER_DOMAINS.items():
        if any(domain == d or domain.endswith(f".{d}") for d in domains):
            return platform
    return None


def _extract_dining_date(text: str, reference_date: date | None = None) -> str:
    iso = ISO_DATE_PATTERN.search(text)
    if iso:
        return iso.group(1)
    m = MONTH_DAY_PATTERN.search(text)
    if m:
        mon = MONTH_MAP[m.group(1)[:3].lower()]
        day = int(m.group(2))
        ref = reference_date or date.today()
        year = int(m.group(3)) if m.group(3) else ref.year
        try:
            candidate = date(year, mon, day)
            if not m.group(3) and candidate < ref - timedelta(days=7):
                candidate = date(year + 1, mon, day)
            return candidate.isoformat()
        except ValueError:
            return ""
    return ""


def parse_notify_email(
    msg: Message,
    venues: list[VenueRule],
    reference_date: date | None = None,
    earliest_time: str = "18:00",
    latest_time: str = "21:00",
) -> ParsedNotifyEmail | None:
    """Parse an official Resy/OpenTable/Tock/DoorDash Notify email within the dining time window."""
    sender = _decode_header_str(msg.get("From"))
    platform = detect_platform_from_sender(sender)
    if platform is None:
        return None

    subject = _decode_header_str(msg.get("Subject"))
    body = _extract_text(msg)
    combined = f"{subject}\n{body}"

    if not NOTIFY_KEYWORDS.search(combined):
        return None

    lower_combined = combined.lower()
    matched_venue: VenueRule | None = None
    for venue in venues:
        if venue.platform != platform:
            continue
        names = (venue.name.lower(),) + venue.aliases
        if any(alias and alias in lower_combined for alias in names):
            matched_venue = venue
            break

    if matched_venue is None:
        return None

    if not _is_within_time_window(combined, earliest_time=earliest_time, latest_time=latest_time):
        return None

    dining_date_str = _extract_dining_date(combined, reference_date=reference_date)
    allowed_domains = PLATFORM_SENDER_DOMAINS[platform]
    deep_link = ""
    for url in URL_PATTERN.findall(combined):
        url_domain = _extract_domain(url)
        if any(url_domain == d or url_domain.endswith(f".{d}") for d in allowed_domains):
            deep_link = url.rstrip(".,;)")
            break

    if not deep_link:
        target_d = date.fromisoformat(dining_date_str) if dining_date_str else (reference_date or date.today())
        deep_link = build_booking_deep_link(matched_venue, target_d, earliest_time=earliest_time)

    msg_id = (msg.get("Message-ID") or f"{sender}|{subject}").strip()
    snippet = re.sub(r"\s+", " ", body).strip()[:300]
    return ParsedNotifyEmail(
        message_id=msg_id,
        platform=platform,
        venue=matched_venue,
        dining_date=dining_date_str,
        sender=sender,
        subject=subject,
        deep_link=deep_link,
        snippet=snippet,
    )


def poll_gmail_imap_readonly(
    settings: Settings,
    store: ReservationStore,
    venues: list[VenueRule],
) -> dict[str, int]:
    """Poll Gmail INBOX strictly read-only for official Resy/OpenTable/Tock Notify emails."""
    if not (settings.email_address and settings.imap_password):
        return {"scanned": 0, "relayed": 0, "skipped": 0}

    since_date = (datetime.now(timezone.utc) - timedelta(hours=settings.imap_lookback_hours)).strftime("%d-%b-%Y")
    scanned = 0
    relayed = 0
    skipped = 0

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as imap:
        imap.login(settings.email_address, settings.imap_password)
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Failed to open Gmail INBOX in read-only mode")

        status, data = imap.search(None, f'(SINCE "{since_date}")')
        if status != "OK" or not data or not data[0]:
            return {"scanned": 0, "relayed": 0, "skipped": 0}

        msg_nums = data[0].split()[-100:]
        for num in msg_nums:
            fetch_status, fetched = imap.fetch(num, "(BODY.PEEK[])")
            if fetch_status != "OK" or not fetched or not isinstance(fetched[0], tuple):
                continue
            msg = email.message_from_bytes(fetched[0][1])
            scanned += 1

            msg_id = (msg.get("Message-ID") or f"uid-{num.decode()}").strip()
            if store.is_imap_processed(msg_id):
                skipped += 1
                continue

            parsed = parse_notify_email(
                msg,
                venues,
                earliest_time=settings.earliest_time,
                latest_time=settings.latest_time,
            )
            if parsed is None:
                store.mark_imap_processed(
                    message_id=msg_id,
                    platform="unknown",
                    subject=_decode_header_str(msg.get("Subject")),
                    sender=_decode_header_str(msg.get("From")),
                    relayed=False,
                )
                continue

            # Prefer pre-filled watch deep link if an active watch matches the venue & date
            active_watch = store.has_active_watch(parsed.venue.venue_id, parsed.dining_date)
            final_link = parsed.deep_link or (active_watch.booking_url if active_watch else "")
            target_d = (
                date.fromisoformat(parsed.dining_date)
                if parsed.dining_date
                else date.today()
            )
            party_links = build_party_deep_links(
                parsed.venue,
                target_d,
                party_sizes=settings.party_sizes,
                earliest_time=settings.earliest_time,
            )

            send_notify_relay_alert(
                settings=settings,
                platform=parsed.platform,
                venue_name=parsed.venue.name,
                dining_date=parsed.dining_date,
                subject_line=parsed.subject,
                sender=parsed.sender,
                deep_link=final_link,
                snippet=parsed.snippet,
                party_links=party_links,
            )
            store.mark_imap_processed(
                message_id=msg_id,
                platform=parsed.platform,
                subject=parsed.subject,
                sender=parsed.sender,
                venue_id=parsed.venue.venue_id,
                relayed=True,
            )
            relayed += 1

    return {"scanned": scanned, "relayed": relayed, "skipped": skipped}
