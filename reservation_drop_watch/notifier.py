"""Human-in-the-loop Discord Webhook and Gmail SMTP notifiers for reservation drops."""

from __future__ import annotations

import json
import smtplib
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timezone
from email.message import EmailMessage
from typing import Sequence
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import NY_TZ, Settings
from .db import DueReminder, WatchRecord


def _post_discord_webhook(webhook_url: str, payload: dict, timeout: int = 15, max_retries: int = 2) -> bool:
    if not webhook_url:
        return False
    body = json.dumps(payload).encode("utf-8")
    for attempt in range(max_retries + 1):
        req = Request(
            webhook_url,
            data=body,
            headers={
                "Content-Type": "application/json",
                "User-Agent": "reservation-drop-watch/1.1 (+human-in-the-loop)",
            },
            method="POST",
        )
        try:
            with urlopen(req, timeout=timeout) as resp:
                return 200 <= resp.status < 300
        except HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < max_retries:
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
                try:
                    wait_s = min(5.0, max(0.5, float(retry_after))) if retry_after else 1.5 * (attempt + 1)
                except ValueError:
                    wait_s = 1.5 * (attempt + 1)
                time.sleep(wait_s)
                continue
            raise RuntimeError(f"Discord webhook delivery failed: {exc}") from exc
        except URLError as exc:
            if attempt < max_retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Discord webhook delivery failed: {exc}") from exc
    return False


def _deliver_dual_channel(settings: Settings, discord_payload: dict, subject: str, body_text: str) -> list[str]:
    """Deliver to Discord and Gmail SMTP concurrently so alerts arrive faster and never block each other."""
    want_discord = bool(settings.discord_webhook_url)
    want_email = bool(settings.email_address and settings.imap_password)
    if not (want_discord or want_email):
        return []

    def _send_discord() -> bool:
        try:
            return _post_discord_webhook(settings.discord_webhook_url, discord_payload)
        except Exception as exc:
            print(f"Warning: Discord notification failed: {exc}", file=sys.stderr)
            return False

    def _send_email() -> bool:
        try:
            return _send_gmail_smtp(settings, subject, body_text)
        except Exception as exc:
            print(f"Warning: Gmail SMTP notification failed: {exc}", file=sys.stderr)
            return False

    channels: list[str] = []
    if want_discord and want_email:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f_disc = pool.submit(_send_discord)
            f_mail = pool.submit(_send_email)
            if f_disc.result():
                channels.append("discord")
            if f_mail.result():
                channels.append("gmail_smtp")
    elif want_discord:
        if _send_discord():
            channels.append("discord")
    elif want_email:
        if _send_email():
            channels.append("gmail_smtp")
    return channels


def _format_dining_date_badge(dining_date_iso: str) -> str:
    """Format YYYY-MM-DD with weekday and prime weekend highlight (Fri/Sat)."""
    if not dining_date_iso:
        return "Check Email"
    try:
        d = date.fromisoformat(dining_date_iso)
    except ValueError:
        return dining_date_iso
    label = d.strftime("%a, %b %d, %Y")
    if d.weekday() in (4, 5):  # Friday or Saturday dinner
        return f"{label} 🔥 PRIME"
    return label


def _send_gmail_smtp(
    settings: Settings,
    subject: str,
    body_text: str,
    timeout: int = 20,
) -> bool:
    if not (settings.email_address and settings.imap_password and settings.alert_email_to):
        return False
    msg = EmailMessage()
    msg["From"] = settings.email_address
    msg["To"] = settings.alert_email_to
    msg["Subject"] = subject
    msg.set_content(body_text)

    with smtplib.SMTP_SSL(settings.smtp_host, settings.smtp_port, timeout=timeout) as smtp:
        smtp.login(settings.email_address, settings.imap_password)
        smtp.send_message(msg)
    return True


def _format_countdown(seconds: int) -> str:
    mins, secs = divmod(max(0, seconds), 60)
    return f"{mins}m {secs:02d}s"


def build_drop_reminder_messages(
    reminder: DueReminder,
    party_links: dict[int, str] | None = None,
    is_top_priority: bool = False,
) -> tuple[str, str, dict]:
    watch = reminder.watch
    countdown = _format_countdown(reminder.seconds_until_drop)
    platform_upper = watch.platform.upper()
    links = party_links or {watch.party_size: watch.booking_url}
    party_summary = "/".join(str(s) for s in sorted(links))
    priority_prefix = "🚨 [TOP PRIORITY] " if is_top_priority else ""
    date_badge = _format_dining_date_badge(watch.dining_date)

    subject = (
        f"{priority_prefix}[DROP IN T-{reminder.stage_minutes}m] {watch.venue_name} ({platform_upper}) — "
        f"Dining {date_badge} (Party {party_summary}, {watch.earliest_time}–{watch.latest_time})"
    )
    link_lines = [f"  Party of {size}: {url}" for size, url in sorted(links.items())]
    body = "\n".join(
        [
            f"{priority_prefix}Human-in-the-Loop Reservation Drop Reminder (T-{reminder.stage_minutes}m)",
            "=" * 64,
            f"Venue:           {watch.venue_name}" + ("  [TOP PRIORITY]" if is_top_priority else ""),
            f"Platform:        {platform_upper}",
            f"Dining Date:     {date_badge}",
            f"Target Window:   {watch.earliest_time}–{watch.latest_time} (6:00 PM – 9:00 PM)",
            f"Exact Drop Time: {watch.drop_at_et}",
            f"Countdown:       ~{countdown}",
            "1-Tap Autofill Links:",
            *link_lines,
            "",
            "Action: Open your desired party-size link now, confirm you are signed in, and book manually at drop time.",
        ]
    )

    discord_links = " | ".join(f"[Party of {size}]({url})" for size, url in sorted(links.items()))
    color = 0xFF0000 if is_top_priority else (0xE74C3C if reminder.stage_minutes <= 10 else 0xF39C12)
    discord_payload: dict = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": f"{priority_prefix}[T-{reminder.stage_minutes}m DROP] {watch.venue_name} ({platform_upper})",
                "url": watch.booking_url,
                "color": color,
                "description": (
                    f"Drops at **{watch.drop_at_et}** (~{countdown} left).\n"
                    f"**1-Tap Autofill Links:** {discord_links}"
                ),
                "fields": [
                    {"name": "Dining Date", "value": date_badge, "inline": True},
                    {"name": "Party Sizes", "value": party_summary, "inline": True},
                    {"name": "Target Window", "value": f"{watch.earliest_time}–{watch.latest_time}", "inline": True},
                ],
                "footer": {"text": "Strictly human-in-the-loop: open link & reserve manually"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    if is_top_priority:
        discord_payload["content"] = f"@here 🚨 **TOP PRIORITY DROP:** {watch.venue_name} ({date_badge}) in T-{reminder.stage_minutes}m!"
    return subject, body, discord_payload


def send_drop_reminder(
    settings: Settings,
    reminder: DueReminder,
    party_links: dict[int, str] | None = None,
    is_top_priority: bool = False,
) -> list[str]:
    subject, body, discord_payload = build_drop_reminder_messages(
        reminder,
        party_links=party_links,
        is_top_priority=is_top_priority,
    )
    return _deliver_dual_channel(settings, discord_payload, subject, body)


def send_notify_relay_alert(
    settings: Settings,
    platform: str,
    venue_name: str,
    dining_date: str,
    subject_line: str,
    sender: str,
    deep_link: str,
    snippet: str,
    party_links: dict[int, str] | None = None,
    is_top_priority: bool = False,
) -> list[str]:
    platform_upper = platform.upper()
    date_label = _format_dining_date_badge(dining_date)
    priority_prefix = "🚨 [TOP PRIORITY] " if is_top_priority else ""
    alert_subject = (
        f"{priority_prefix}🔥 [CANCELLATION / TABLE AVAILABLE] {venue_name} ({platform_upper}) — {date_label}"
    )
    extra_lines = [f"  Party of {size}: {url}" for size, url in sorted((party_links or {}).items())]
    body = "\n".join(
        [
            f"{priority_prefix}🔥 CANCELLATION / TABLE OPENED ({platform_upper} Notify Relay)",
            "=" * 64,
            f"Venue:           {venue_name}" + ("  [TOP PRIORITY]" if is_top_priority else ""),
            f"Platform:        {platform_upper}",
            f"Matched Date:    {date_label}",
            f"Target Window:   {settings.earliest_time}–{settings.latest_time}",
            f"Original Email:  {subject_line}",
            f"From:            {sender}",
            f"Direct Link:     {deep_link}",
            *(["1-Tap Autofill Links:", *extra_lines] if extra_lines else []),
            "",
            f"Excerpt: {snippet[:300]}",
            "",
            "Action: Tap the link immediately — someone canceled and a table is open now!",
        ]
    )
    discord_extra = (
        "\n**Autofill Links:** " + " | ".join(f"[Party of {s}]({u})" for s, u in sorted(party_links.items()))
        if party_links
        else ""
    )
    discord_payload: dict = {
        "username": "NYC Reservation Drop Watch",
        "content": (
            f"@here {priority_prefix}🔥 **CANCELLATION / TABLE OPENED** at **{venue_name}** ({date_label})!"
        ),
        "embeds": [
            {
                "title": f"{priority_prefix}🔥 [TABLE AVAILABLE] {venue_name} ({platform_upper})",
                "url": deep_link,
                "color": 0xFF0000 if is_top_priority else 0x2ECC71,
                "description": (
                    f"Someone canceled — official **{platform_upper}** Notify/waitlist table opened!\n"
                    f"Subject: `{subject_line}`\n"
                    f"[Open Direct Booking Link]({deep_link}){discord_extra}"
                ),
                "fields": [
                    {"name": "Venue", "value": venue_name, "inline": True},
                    {"name": "Date", "value": date_label, "inline": True},
                    {"name": "Window", "value": f"{settings.earliest_time}–{settings.latest_time}", "inline": True},
                ],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return _deliver_dual_channel(settings, discord_payload, alert_subject, body)


def send_daily_drop_digest(
    settings: Settings,
    target_et_date: date,
    drops: Sequence[WatchRecord],
    top_priority_venue_ids: set[str],
    party_links_by_watch: dict[str, dict[int, str]],
) -> list[str]:
    """Post a concise morning cheat-sheet of all NYC reservation drops opening today."""
    if not drops:
        return []

    ordered = sorted(
        drops,
        key=lambda w: (0 if w.venue_id in top_priority_venue_ids else 1, w.drop_at_utc, w.venue_name),
    )
    today_label = target_et_date.strftime("%a, %b %d, %Y")
    subject = f"[TODAY'S NYC DROPS] {len(ordered)} reservation drop(s) on {today_label}"

    text_lines = [f"NYC Reservation Drop Watch — Morning Cheat Sheet ({today_label})", "=" * 64]
    embed_lines: list[str] = []
    for w in ordered:
        is_top = w.venue_id in top_priority_venue_ids
        time_part = w.drop_at_et.split(" ", 1)[-1] if " " in w.drop_at_et else w.drop_at_et
        dine_badge = _format_dining_date_badge(w.dining_date)
        links = party_links_by_watch.get(w.watch_id) or {w.party_size: w.booking_url}
        link_md = " | ".join(f"[{s}p]({u})" for s, u in sorted(links.items()))
        prefix = "🚨 **TOP** " if is_top else "• "
        embed_lines.append(f"{prefix}**{time_part}** — **{w.venue_name}** ({w.platform.upper()}) → Dine *{dine_badge}* · {link_md}")
        text_lines.append(f"- {time_part} | {w.venue_name} ({w.platform.upper()}) | Dine {dine_badge} | {w.booking_url}")

    discord_payload = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": f"📅 Today's NYC Reservation Drops — {today_label}",
                "color": 0x5865F2,
                "description": "\n".join(embed_lines)[:4000],
                "footer": {"text": "Window: 6:00 PM – 9:00 PM ET • Tap 2p / 4p / 6p link before drop time"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return _deliver_dual_channel(settings, discord_payload, subject, "\n".join(text_lines))


def send_link_audit_alert(
    settings: Settings,
    failures: Sequence[object],
    total_venues: int,
) -> list[str]:
    """Alert Discord + Gmail when the daily reservation link audit finds broken or drifted links."""
    subject = f"[LINK AUDIT ALERT] {len(failures)}/{total_venues} reservation link(s) need attention"
    lines = [
        "Daily Reservation Link Audit — Issues Detected",
        "=" * 64,
        f"Audited Venues: {total_venues} | Failed: {len(failures)}",
        "",
    ]
    embed_fields: list[dict] = []
    for f in failures:
        venue_name = getattr(f, "venue_name", "Unknown")
        platform = getattr(f, "platform", "")
        issues = "; ".join(getattr(f, "issues", ()))
        lines.append(f"- {venue_name} ({platform}): {issues}")
        embed_fields.append({"name": f"{venue_name} ({platform})", "value": issues[:1000], "inline": False})

    body = "\n".join(lines)
    discord_payload = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": f"[LINK AUDIT ALERT] {len(failures)} venue link(s) need updating",
                "color": 0xE67E22,
                "description": "The daily booking-link audit detected broken links or platform changes:",
                "fields": embed_fields[:10],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return _deliver_dual_channel(settings, discord_payload, subject, body)


def send_test_alert(
    settings: Settings,
    venue_count: int,
    active_watches: int,
    next_drop_summary: str,
) -> list[str]:
    now_local = datetime.now(timezone.utc).astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M:%S %p %Z")
    stages = ",".join(f"T-{m}m" for m in settings.reminder_minutes)
    subject = "[TEST ALERT] reservation-drop-watch live workflow check"
    body = "\n".join(
        [
            "reservation-drop-watch — Live Human-in-the-Loop Alert Test",
            "=" * 64,
            f"Timestamp (ET):  {now_local}",
            f"NYC Venues:      {venue_count} (4 Charles Prime Rib = TOP PRIORITY)",
            f"Active Watches:  {active_watches} rolling date watches",
            f"Reminder Stages: {stages} (+ T-5m for Top Priority, grace={settings.reminder_grace_seconds}s)",
            f"Next Drop:       {next_drop_summary}",
            "",
            "Status: Discord webhook & Gmail SMTP alerting pipeline is operational.",
        ]
    )
    discord_payload = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": "[TEST ALERT] reservation-drop-watch is live",
                "color": 0x2ECC71,
                "description": (
                    "Manual `workflow_dispatch` test alert succeeded.\n"
                    "Mode: strictly human-in-the-loop (countdowns, 1-tap deep links, cancellation Notify relay)."
                ),
                "fields": [
                    {"name": "Tracked NYC Venues", "value": str(venue_count), "inline": True},
                    {"name": "Active Watches", "value": str(active_watches), "inline": True},
                    {"name": "Reminder Stages", "value": stages, "inline": True},
                    {"name": "Next Upcoming Drop", "value": next_drop_summary, "inline": False},
                ],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }

    return _deliver_dual_channel(settings, discord_payload, subject, body)
