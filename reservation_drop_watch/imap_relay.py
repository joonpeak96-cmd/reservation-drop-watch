"""Read-only Gmail IMAP relay strictly for official cancellation / Notify table openings."""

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
    "doordash": (
        "doordash.com",
        "sevenrooms.com",
        "the86.nyc",
        "thecornerstoresoho.com",
        "cafecharmantnyc.com",
        "oresh.com",
    ),
    "sevenrooms": ("sevenrooms.com",),
}

# Only genuine Notify / cancellation / waitlist table-opening alerts
NOTIFY_CANCELLATION_KEYWORDS = re.compile(
    r"\b(resy\s+notify|notify\s+alert|table\s+is\s+available|tables?\s+available|"
    r"table\s+just\s+opened|just\s+opened|spots?\s+available|spot\s+opened|"
    r"waitlist\s+(spot|table|opening|available)|reservation\s+available|"
    r"available\s+for\s+you|open\s+table\s+alert|new\s+availability|cancellation\s+opening)\b",
    re.IGNORECASE,
)

# Strictly exclude the user's OWN reservation confirmations, reminders, receipts, and self-cancellations
SELF_BOOKING_EXCLUSION_PATTERN = re.compile(
    r"(\byour\s+reservation\s+(is\s+confirmed|at\b|has\s+been\s+cancel|was\s+cancel|reminder)\b|"
    r"\breservation\s+confirmed\b|\bbooking\s+confirmed\b|\bconfirmation\s*(#|number|code)\b|"
    r"\bwe\s+look\s+forward\s+to\s+seeing\s+you\b|\bupcoming\s+reservation\b|"
    r"\byou\s+cancel(?:ed|led)\s+your\s+reservation\b|\bhow\s+was\s+your\b|"
    r"\brate\s+your\s+experience\b|\bthank\s+you\s+for\s+dining\b|\bwelcome\s+to\s+resy\b|"
    r"\bverify\s+your\s+email\b|\byour\s+receipt\b)",
    re.IGNORECASE,
)

SELF_ALERT_SUBJECT_PREFIXES: tuple[str, ...] = (
    "[drop in",
    "[test alert]",
    "[link audit",
    "[resy notify]",
    "[opentable notify]",
    "[tock notify]",
    "[doordash notify]",
    "[sevenrooms notify]",
    "🚨 [top priority]",
    "🔥 [cancellation",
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


def _extract_email_addr(raw: str) -> str:
    m = re.search(r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+)", raw or "")
    return m.group(1).lower() if m else ""


def _extract_domain(raw: str) -> str:
    val = (raw or "").strip().lower()
    if "@" in val and "://" not in val:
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
    own_email_address: str = "",
) -> ParsedNotifyEmail | None:
    """Parse ONLY genuine cancellation/Notify table-opening emails; ignore own bookings & self-sent alerts."""
    sender = _decode_header_str(msg.get("From"))
    subject = _decode_header_str(msg.get("Subject"))

    # Never relay self-sent emails or our own automated alert emails
    if own_email_address and _extract_email_addr(sender) == own_email_address.strip().lower():
        return None
    subj_lower = subject.strip().lower()
    if any(subj_lower.startswith(prefix) for prefix in SELF_ALERT_SUBJECT_PREFIXES):
        return None

    platform = detect_platform_from_sender(sender)
    if platform is None:
        return None

    body = _extract_text(msg)
    combined = f"{subject}\n{body}"

    # Ignore personal booking confirmations, upcoming reminders, receipts, and self-cancellations
    if SELF_BOOKING_EXCLUSION_PATTERN.search(combined):
        return None

    # Require explicit cancellation / Notify table-available language
    if not NOTIFY_CANCELLATION_KEYWORDS.search(combined):
        return None

    lower_combined = combined.lower()
    matched_venue: VenueRule | None = None
    for venue in venues:
        # DoorDash & SevenRooms share backend domains, so allow cross-matching between them
        compatible = venue.platform == platform or {venue.platform, platform}.issubset({"doordash", "sevenrooms"})
        if not compatible:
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
        platform=matched_venue.platform,
        venue=matched_venue,
        dining_date=dining_date_str,
        sender=sender,
        subject=subject,
        deep_link=deep_link,
        snippet=snippet,
    )


def _parse_uid_fetch_pairs(fetched: list) -> list[tuple[int, bytes]]:
    """Extract (uid, raw_bytes) pairs from an imap.uid('fetch', ...) response."""
    pairs: list[tuple[int, bytes]] = []
    for entry in fetched or []:
        if not isinstance(entry, tuple) or len(entry) < 2:
            continue
        meta_bytes, payload_bytes = entry[0], entry[1]
        if not isinstance(meta_bytes, (bytes, bytearray)) or not isinstance(payload_bytes, (bytes, bytearray)):
            continue
        m = re.search(rb"UID\s+(\d+)", meta_bytes)
        if m:
            pairs.append((int(m.group(1)), bytes(payload_bytes)))
    return pairs


def poll_gmail_imap_readonly(
    settings: Settings,
    store: ReservationStore,
    venues: list[VenueRule],
) -> dict[str, int | bool]:
    """Read-only Gmail IMAP poller with UIDNEXT O(1) short-circuit, UID range search & header-first filtering."""
    if not (settings.email_address and settings.imap_password):
        return {
            "scanned": 0,
            "headers_checked": 0,
            "bodies_fetched": 0,
            "relayed": 0,
            "skipped": 0,
            "short_circuited": False,
        }

    since_date = (datetime.now(timezone.utc) - timedelta(hours=settings.imap_lookback_hours)).strftime("%d-%b-%Y")
    scanned = 0
    headers_checked = 0
    bodies_fetched = 0
    relayed = 0
    skipped = 0
    own_lower = settings.email_address.strip().lower()

    with imaplib.IMAP4_SSL(settings.imap_host, settings.imap_port) as imap:
        imap.login(settings.email_address, settings.imap_password)
        status, _ = imap.select("INBOX", readonly=True)
        if status != "OK":
            raise RuntimeError("Failed to open Gmail INBOX in read-only mode")

        _, uidval_resp = imap.response("UIDVALIDITY")
        uidvalidity = (
            uidval_resp[0].decode("ascii", errors="ignore").strip()
            if uidval_resp and uidval_resp[0]
            else ""
        )
        _, uidnext_resp = imap.response("UIDNEXT")
        uidnext_str = (
            uidnext_resp[0].decode("ascii", errors="ignore").strip()
            if uidnext_resp and uidnext_resp[0]
            else ""
        )
        uidnext = int(uidnext_str) if uidnext_str.isdigit() else 0

        prev_uidvalidity = store.get_meta("imap_uidvalidity")
        prev_last_uid_raw = store.get_meta("imap_last_uid")
        prev_last_uid = int(prev_last_uid_raw) if (prev_uidvalidity == uidvalidity and prev_last_uid_raw.isdigit()) else 0

        # O(1) instant short-circuit: if UIDNEXT <= prev_last_uid + 1, zero new messages arrived!
        if prev_last_uid > 0 and uidnext > 0 and uidnext <= prev_last_uid + 1:
            return {
                "scanned": 0,
                "headers_checked": 0,
                "bodies_fetched": 0,
                "relayed": 0,
                "skipped": 0,
                "short_circuited": True,
            }

        # Native O(1) UID range search when resuming from high-water UID
        if prev_last_uid > 0:
            status, data = imap.uid("search", None, f"UID {prev_last_uid + 1}:*")
        else:
            status, data = imap.uid("search", None, f'(SINCE "{since_date}")')

        if status != "OK" or not data or not data[0]:
            return {
                "scanned": 0,
                "headers_checked": 0,
                "bodies_fetched": 0,
                "relayed": 0,
                "skipped": 0,
                "short_circuited": False,
            }

        all_uids = sorted(int(u) for u in data[0].split() if u.isdigit())
        target_uids = [u for u in all_uids if u > prev_last_uid][-120:] if prev_last_uid > 0 else all_uids[-120:]
        if not target_uids:
            return {
                "scanned": 0,
                "headers_checked": 0,
                "bodies_fetched": 0,
                "relayed": 0,
                "skipped": 0,
                "short_circuited": False,
            }

        candidate_uids: list[tuple[int, str, str, str]] = []
        # Phase 1: Batched header-only fetch (tiny payload, skips bodies for unrelated/own mail)
        for idx in range(0, len(target_uids), 50):
            batch = target_uids[idx : idx + 50]
            uid_set = ",".join(str(u) for u in batch)
            fetch_status, fetched = imap.uid(
                "fetch", uid_set, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM SUBJECT)])"
            )
            if fetch_status != "OK" or not fetched:
                continue
            for uid, hdr_bytes in _parse_uid_fetch_pairs(fetched):
                headers_checked += 1
                hdr_msg = email.message_from_bytes(hdr_bytes)
                msg_id = (hdr_msg.get("Message-ID") or f"uid-{uid}").strip()
                if store.is_imap_processed(msg_id):
                    skipped += 1
                    continue
                sender = _decode_header_str(hdr_msg.get("From"))
                subject = _decode_header_str(hdr_msg.get("Subject"))
                if own_lower and _extract_email_addr(sender) == own_lower:
                    skipped += 1
                    continue
                if any(subject.strip().lower().startswith(p) for p in SELF_ALERT_SUBJECT_PREFIXES):
                    skipped += 1
                    continue
                if detect_platform_from_sender(sender) is None:
                    skipped += 1
                    continue
                candidate_uids.append((uid, msg_id, sender, subject))

        # Phase 2: Batch-fetch full bodies ONLY for unseen emails from official reservation platforms
        if candidate_uids:
            meta_by_uid = {uid: (msg_id, sender, subject) for uid, msg_id, sender, subject in candidate_uids}
            uid_set = ",".join(str(u) for u in meta_by_uid)
            fetch_status, fetched = imap.uid("fetch", uid_set, "(BODY.PEEK[])")
            pairs = _parse_uid_fetch_pairs(fetched) if fetch_status == "OK" else []
            for uid, raw_bytes in pairs:
                if uid not in meta_by_uid:
                    continue
                msg_id, sender, subject = meta_by_uid[uid]
                bodies_fetched += 1
                scanned += 1
                msg = email.message_from_bytes(raw_bytes)

                parsed = parse_notify_email(
                    msg,
                    venues,
                    earliest_time=settings.earliest_time,
                    latest_time=settings.latest_time,
                    own_email_address=settings.email_address,
                )
                if parsed is None:
                    store.mark_imap_processed(
                        message_id=msg_id,
                        platform=detect_platform_from_sender(sender) or "unknown",
                        subject=subject,
                        sender=sender,
                        relayed=False,
                    )
                    continue

                active_watch = store.has_active_watch(parsed.venue.venue_id, parsed.dining_date)
                final_link = parsed.deep_link or (active_watch.booking_url if active_watch else "")
                target_d = date.fromisoformat(parsed.dining_date) if parsed.dining_date else date.today()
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
                    is_top_priority=parsed.venue.is_top_priority,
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

        max_seen_uid = max(target_uids)
        if uidvalidity:
            store.set_meta("imap_uidvalidity", uidvalidity)
        store.set_meta("imap_last_uid", str(max_seen_uid))

    return {
        "scanned": scanned,
        "headers_checked": headers_checked,
        "bodies_fetched": bodies_fetched,
        "relayed": relayed,
        "skipped": skipped,
        "short_circuited": False,
    }
