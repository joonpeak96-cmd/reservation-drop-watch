"""Discord channel command intake (!add / !remove / !list / !rules) and rules poster (stdlib only)."""

from __future__ import annotations

import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen

from .config import Settings
from .db import ReservationStore
from .link_audit import audit_venue_link
from .notifier import _post_discord_webhook
from .venues import VenueRule, load_venues

DISCORD_API_BASE = "https://discord.com/api/v10"
URL_PATTERN = re.compile(r"https?://[^\s<>\"'\)\]]+", re.IGNORECASE)


def _discord_bot_request(
    method: str,
    path: str,
    bot_token: str,
    payload: dict | None = None,
    timeout: int = 15,
) -> object:
    url = f"{DISCORD_API_BASE}{path}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = Request(
        url,
        data=data,
        headers={
            "Authorization": f"Bot {bot_token}",
            "Content-Type": "application/json",
            "User-Agent": "reservation-drop-watch/1.0 (+human-in-the-loop)",
        },
        method=method,
    )
    with urlopen(req, timeout=timeout) as resp:
        raw = resp.read().decode("utf-8", errors="replace")
        return json.loads(raw) if raw.strip() else {}


def _slug_to_title(slug: str) -> str:
    cleaned = re.sub(r"[-_]+", " ", slug).strip()
    cleaned = re.sub(r"\b(reservations|new york|nyc|ny)\b", "", cleaned, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned.title() if cleaned else slug


def parse_booking_url_to_venue(url: str, custom_name: str = "") -> dict | None:
    """Parse a direct Resy, OpenTable, Tock, SevenRooms, or DoorDash URL into a venue dict."""
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    parts = [p for p in parsed.path.strip("/").split("/") if p]

    platform = ""
    slug = ""
    if host == "resy.com":
        # /cities/new-york-ny/venues/<slug> OR /cities/ny/<slug>
        if "venues" in parts:
            idx = parts.index("venues")
            if idx + 1 < len(parts):
                platform, slug = "resy", parts[idx + 1]
        elif len(parts) >= 3 and parts[0] == "cities":
            platform, slug = "resy", parts[2]
    elif host == "opentable.com":
        if len(parts) >= 2 and parts[0] == "r":
            platform, slug = "opentable", parts[1]
    elif host == "exploretock.com":
        if parts:
            platform, slug = "tock", parts[0]
    elif host == "sevenrooms.com" or host.endswith(".sevenrooms.com"):
        if "explore" in parts:
            idx = parts.index("explore")
            if idx + 1 < len(parts):
                platform, slug = "sevenrooms", parts[idx + 1]
        elif "reservations" in parts:
            idx = parts.index("reservations")
            if idx + 1 < len(parts):
                platform, slug = "sevenrooms", parts[idx + 1]
    elif host == "doordash.com":
        if "r" in parts and "reservations" in parts:
            idx = parts.index("r")
            if idx + 1 < len(parts):
                platform, slug = "doordash", parts[idx + 1]

    if not (platform and slug):
        return None

    name = custom_name.strip() or _slug_to_title(slug)
    venue_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or slug.lower()
    return {
        "venue_id": venue_id,
        "name": name,
        "neighborhood": "NYC",
        "platform": platform,
        "slug": slug,
        "rule_type": "rolling_days",
        "days_in_advance": 14,
        "release_hour": 9,
        "release_minute": 0,
        "aliases": sorted({name.lower(), venue_id.replace("-", " ")}),
    }


def parse_add_command(content: str) -> tuple[dict | None, str]:
    """Parse `!add <URL>` or `!add Name | platform | slug | 30d | 10:00`."""
    body = re.sub(r"^!add\s+", "", (content or "").strip(), flags=re.IGNORECASE).strip()
    if not body:
        return None, "Usage: `!add <Resy/OpenTable/Tock/SevenRooms/DoorDash URL>` or `!add Name | platform | slug | 30d | 10:00`"

    if "|" in body:
        cols = [c.strip() for c in body.split("|")]
        if len(cols) < 3:
            return None, "Expected at least 3 fields: `!add Name | platform | slug | [days]d | [HH:MM]`"
        name, platform, slug = cols[0], cols[1].lower(), cols[2].strip()
        if platform not in ("resy", "opentable", "tock", "sevenrooms", "doordash"):
            return None, f"Unsupported platform `{platform}` (use resy, opentable, tock, sevenrooms, or doordash)"
        days = 14
        if len(cols) >= 4 and cols[3]:
            m_days = re.search(r"(\d+)", cols[3])
            if m_days:
                days = int(m_days.group(1))
        hour, minute = 9, 0
        if len(cols) >= 5 and cols[4]:
            m_time = re.match(r"(\d{1,2})(?::(\d{2}))?", cols[4])
            if m_time:
                hour = max(0, min(23, int(m_time.group(1))))
                minute = max(0, min(59, int(m_time.group(2) or 0)))
        venue_id = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        return (
            {
                "venue_id": venue_id,
                "name": name,
                "neighborhood": "NYC",
                "platform": platform,
                "slug": slug,
                "rule_type": "rolling_days",
                "days_in_advance": days,
                "release_hour": hour,
                "release_minute": minute,
                "aliases": sorted({name.lower(), venue_id.replace("-", " ")}),
            },
            "Parsed structured !add command",
        )

    urls = URL_PATTERN.findall(body)
    if not urls:
        return None, "Please include a direct Resy, OpenTable, Tock, SevenRooms, or DoorDash reservation URL."

    custom_name = URL_PATTERN.sub("", body).strip(" -|:,")
    venue = parse_booking_url_to_venue(urls[0], custom_name=custom_name)
    if venue is None:
        return None, "Could not recognize a Resy, OpenTable, Tock, SevenRooms, or DoorDash booking URL."
    return venue, "Parsed URL !add command"


def build_rules_embed_payload(venues: list[VenueRule]) -> dict:
    """Build the formatted Discord Server Rules & Commands card for reservation-drop-watch."""
    top_names = ", ".join(v.name for v in venues if v.is_top_priority) or "None"
    return {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": "🍽️ NYC Reservation Drop Watch — Bot Rules & Commands",
                "color": 0x5865F2,
                "description": (
                    "**Strictly Human-in-the-Loop:** Countdowns, pre-filled 1-tap booking links, and read-only "
                    "cancellation Notify alerts only — **no auto-booking, no botting, and no CAPTCHA bypass**."
                ),
                "fields": [
                    {
                        "name": "🚨 Priority & Dining Window",
                        "value": (
                            f"• **Top Priority:** `{top_names}` (always alerted first + extra `T-5m` ping + `@here`)\n"
                            "• **Dining Hours:** `6:00 PM – 9:00 PM` (`18:00–21:00` ET)\n"
                            "• **1-Tap Autofill Links:** Pre-filled for **Party of 2, 4, and 6** guests\n"
                            "• **Reminder Stages:** `T-90m` (anti-skip), `T-20m`, `T-10m` (+ `T-5m` for Top Priority)"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "🔥 Cancellations & Daily Audit",
                        "value": (
                            f"• **Tracked Venues:** `{len(venues)}` NYC restaurants across Resy, DoorDash, OpenTable, SevenRooms & Tock\n"
                            "• **Morning Cheat Sheet:** Posts today's full drop schedule + 2p/4p/6p links each morning around **7:00 AM ET** (with `🔥 FRI/SAT PRIME` badges)\n"
                            "• **Cancellations Only:** Flags real Notify/waitlist table openings (`🔥 [CANCELLATION / TABLE AVAILABLE]`); ignores your own confirmations & self-sent emails\n"
                            "• **Daily Link Audit:** Runs every day at **7:00 AM ET** concurrently to verify all booking links & detect platform switches"
                        ),
                        "inline": False,
                    },
                    {
                        "name": "💬 Discord Commands (Active once Bot Token + Channel ID are set)",
                        "value": (
                            "• `!add <Resy/OpenTable/Tock/SevenRooms/DoorDash URL>` — Auto-add a restaurant\n"
                            "• `!add Name | platform | slug | 30d | 10:00` — Add with exact drop window\n"
                            "• `!remove <Restaurant Name>` — Remove a restaurant\n"
                            "• `!list` — Show active restaurants | `!rules` — Repost these rules"
                        ),
                        "inline": False,
                    },
                ],
                "footer": {"text": "100% Free on GitHub Actions • Zero Local Resources • Monthly Keep-Alive Enabled"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }


def post_rules_to_discord(settings: Settings, venues: list[VenueRule]) -> bool:
    if not settings.discord_webhook_url:
        return False
    return _post_discord_webhook(settings.discord_webhook_url, build_rules_embed_payload(venues))


def apply_discord_messages(
    messages: list[dict],
    venues_path: Path,
    allowed_user_ids: tuple[str, ...] = (),
    verify_live: bool = False,
) -> tuple[bool, list[str]]:
    """Process Discord messages oldest-first, mutating venues JSON if valid !add/!remove commands found."""
    raw = json.loads(venues_path.read_text(encoding="utf-8"))
    venues_list: list[dict] = list(raw.get("venues", []))
    changed = False
    replies: list[str] = []

    for msg in sorted(messages, key=lambda m: int(m.get("id", "0"))):
        author = msg.get("author") or {}
        if author.get("bot"):
            continue
        author_id = str(author.get("id") or "")
        if allowed_user_ids and author_id not in allowed_user_ids:
            continue

        content = str(msg.get("content") or "").strip()
        lower = content.lower()

        if lower.startswith("!add "):
            entry, parse_msg = parse_add_command(content)
            if entry is None:
                replies.append(f"⚠️ Could not add venue: {parse_msg}")
                continue
            rule = VenueRule(
                venue_id=entry["venue_id"],
                name=entry["name"],
                neighborhood=entry["neighborhood"],
                platform=entry["platform"],
                slug=entry["slug"],
                rule_type=entry["rule_type"],
                release_hour=entry["release_hour"],
                release_minute=entry["release_minute"],
                days_in_advance=entry["days_in_advance"],
                aliases=tuple(entry["aliases"]),
            )
            audit = audit_venue_link(rule, check_live=verify_live)
            if not audit.ok:
                replies.append(f"⚠️ Link audit rejected `{entry['name']}`: {'; '.join(audit.issues)}")
                continue
            if any(v.get("venue_id") == entry["venue_id"] for v in venues_list):
                replies.append(f"ℹ️ `{entry['name']}` is already being watched.")
                continue
            venues_list.append(entry)
            changed = True
            replies.append(
                f"✅ Added **{entry['name']}** (`{entry['platform'].upper()}`, "
                f"{entry['days_in_advance']}d @ {entry['release_hour']:02d}:{entry['release_minute']:02d} ET) "
                f"→ {audit.booking_url}"
            )

        elif lower.startswith("!remove "):
            target = content[8:].strip().lower()
            before = len(venues_list)
            venues_list = [
                v
                for v in venues_list
                if v.get("venue_id", "").lower() != target
                and v.get("name", "").lower() != target
                and target not in [a.lower() for a in v.get("aliases", [])]
            ]
            if len(venues_list) < before:
                changed = True
                replies.append(f"🗑️ Removed **{content[8:].strip()}** from watch list.")
            else:
                replies.append(f"⚠️ Venue `{content[8:].strip()}` not found in watch list.")

        elif lower == "!list":
            names = ", ".join(v.get("name", "") for v in venues_list)
            replies.append(f"🍽️ Watching **{len(venues_list)}** NYC venues: {names}")

        elif lower in ("!rules", "!help"):
            replies.append("__POST_RULES__")

    if changed:
        raw["venues"] = venues_list
        venues_path.write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")

    return changed, replies


def poll_discord_commands(
    settings: Settings,
    store: ReservationStore,
    verify_live: bool = True,
) -> dict[str, object]:
    """Poll Discord channel via official REST API when DISCORD_BOT_TOKEN & channel ID are configured."""
    if not (settings.discord_bot_token and settings.discord_channel_id):
        return {
            "skipped": True,
            "reason": "DISCORD_BOT_TOKEN or RES_DISCORD_CHANNEL_ID not configured",
            "checked": 0,
            "config_changed": False,
            "replies_sent": 0,
        }

    last_id = store.get_meta("discord_last_message_id")
    query = f"?after={last_id}&limit=50" if last_id else "?limit=20"
    try:
        raw_msgs = _discord_bot_request(
            "GET",
            f"/channels/{settings.discord_channel_id}/messages{query}",
            settings.discord_bot_token,
        )
    except (HTTPError, URLError, OSError, ValueError) as exc:
        print(f"Warning: Discord intake poll failed: {exc}", file=sys.stderr)
        return {"skipped": False, "checked": 0, "config_changed": False, "replies_sent": 0, "errors": 1}

    messages = raw_msgs if isinstance(raw_msgs, list) else []
    if not messages:
        return {"skipped": False, "checked": 0, "config_changed": False, "replies_sent": 0}

    newest_id = str(max(int(m.get("id", "0")) for m in messages))
    # First-ever run with no cursor: seed cursor to newest message so we don't replay historical chat
    if not last_id:
        store.set_meta("discord_last_message_id", newest_id)
        return {
            "skipped": False,
            "seeded_cursor": newest_id,
            "checked": len(messages),
            "config_changed": False,
            "replies_sent": 0,
        }

    changed, replies = apply_discord_messages(
        messages,
        venues_path=settings.venues_path,
        allowed_user_ids=settings.discord_allowed_user_ids,
        verify_live=verify_live,
    )
    store.set_meta("discord_last_message_id", newest_id)

    replies_sent = 0
    for reply in replies:
        if reply == "__POST_RULES__":
            if post_rules_to_discord(settings, load_venues(settings.venues_path)):
                replies_sent += 1
        else:
            try:
                _discord_bot_request(
                    "POST",
                    f"/channels/{settings.discord_channel_id}/messages",
                    settings.discord_bot_token,
                    payload={"content": reply[:1900]},
                )
                replies_sent += 1
            except (HTTPError, URLError, OSError):
                if settings.discord_webhook_url:
                    _post_discord_webhook(settings.discord_webhook_url, {"content": reply[:1900]})
                    replies_sent += 1

    return {
        "skipped": False,
        "checked": len(messages),
        "config_changed": changed,
        "replies_sent": replies_sent,
    }
