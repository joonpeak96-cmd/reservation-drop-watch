"""Human-in-the-loop Discord Webhook and Gmail SMTP notifiers for reservation drops."""

from __future__ import annotations

import json
import smtplib
from datetime import datetime, timezone
from email.message import EmailMessage
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from .config import NY_TZ, Settings
from .db import DueReminder


def _post_discord_webhook(webhook_url: str, payload: dict, timeout: int = 15) -> bool:
    if not webhook_url:
        return False
    body = json.dumps(payload).encode("utf-8")
    req = Request(
        webhook_url,
        data=body,
        headers={
            "Content-Type": "application/json",
            "User-Agent": "reservation-drop-watch/1.0 (+human-in-the-loop)",
        },
        method="POST",
    )
    try:
        with urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except (HTTPError, URLError) as exc:
        raise RuntimeError(f"Discord webhook delivery failed: {exc}") from exc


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


def build_drop_reminder_messages(reminder: DueReminder) -> tuple[str, str, dict]:
    watch = reminder.watch
    countdown = _format_countdown(reminder.seconds_until_drop)
    platform_upper = watch.platform.upper()

    subject = (
        f"[DROP IN T-{reminder.stage_minutes}m] {watch.venue_name} ({platform_upper}) — "
        f"Dining {watch.dining_date} (Party of {watch.party_size})"
    )
    body = "\n".join(
        [
            f"Human-in-the-Loop Reservation Drop Reminder (T-{reminder.stage_minutes}m)",
            "=" * 64,
            f"Venue:           {watch.venue_name}",
            f"Platform:        {platform_upper}",
            f"Dining Date:     {watch.dining_date}",
            f"Party / Window:  Party of {watch.party_size} ({watch.earliest_time}–{watch.latest_time})",
            f"Exact Drop Time: {watch.drop_at_et}",
            f"Countdown:       ~{countdown}",
            f"1-Tap Deep Link: {watch.booking_url}",
            "",
            "Action: Open the 1-tap deep link now, confirm you are signed in, and book manually at drop time.",
        ]
    )

    color = 0xE74C3C if reminder.stage_minutes <= 10 else 0xF39C12
    discord_payload = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": f"[T-{reminder.stage_minutes}m DROP] {watch.venue_name} ({platform_upper})",
                "url": watch.booking_url,
                "color": color,
                "description": (
                    f"Drops at **{watch.drop_at_et}** (~{countdown} left).\n"
                    f"[Open 1-Tap Pre-Filled Booking Link]({watch.booking_url})"
                ),
                "fields": [
                    {"name": "Dining Date", "value": watch.dining_date, "inline": True},
                    {"name": "Party Size", "value": str(watch.party_size), "inline": True},
                    {"name": "Target Window", "value": f"{watch.earliest_time}–{watch.latest_time}", "inline": True},
                ],
                "footer": {"text": "Strictly human-in-the-loop: open link & reserve manually"},
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    return subject, body, discord_payload


def send_drop_reminder(settings: Settings, reminder: DueReminder) -> list[str]:
    subject, body, discord_payload = build_drop_reminder_messages(reminder)
    channels: list[str] = []
    if settings.discord_webhook_url and _post_discord_webhook(settings.discord_webhook_url, discord_payload):
        channels.append("discord")
    if settings.email_address and settings.imap_password and _send_gmail_smtp(settings, subject, body):
        channels.append("gmail_smtp")
    return channels


def send_notify_relay_alert(
    settings: Settings,
    platform: str,
    venue_name: str,
    dining_date: str,
    subject_line: str,
    sender: str,
    deep_link: str,
    snippet: str,
) -> list[str]:
    platform_upper = platform.upper()
    date_label = dining_date or "Check Email"
    alert_subject = f"[{platform_upper} NOTIFY] {venue_name} — Cancellation / Table Available ({date_label})"
    body = "\n".join(
        [
            f"Urgent {platform_upper} Notify Cancellation Relay (Read-Only Gmail IMAP)",
            "=" * 64,
            f"Venue:           {venue_name}",
            f"Platform:        {platform_upper}",
            f"Matched Date:    {date_label}",
            f"Original Email:  {subject_line}",
            f"From:            {sender}",
            f"1-Tap Deep Link: {deep_link}",
            "",
            f"Excerpt: {snippet[:300]}",
            "",
            "Action: Tap the link immediately to review and book manually.",
        ]
    )
    discord_payload = {
        "username": "NYC Reservation Drop Watch",
        "embeds": [
            {
                "title": f"[{platform_upper} NOTIFY] {venue_name} Table Opened!",
                "url": deep_link,
                "color": 0x2ECC71,
                "description": (
                    f"Official **{platform_upper}** Notify/waitlist email received.\n"
                    f"Subject: `{subject_line}`\n"
                    f"[Open 1-Tap Booking Link]({deep_link})"
                ),
                "fields": [
                    {"name": "Venue", "value": venue_name, "inline": True},
                    {"name": "Date", "value": date_label, "inline": True},
                ],
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
        ],
    }
    channels: list[str] = []
    if settings.discord_webhook_url and _post_discord_webhook(settings.discord_webhook_url, discord_payload):
        channels.append("discord")
    if settings.email_address and settings.imap_password and _send_gmail_smtp(settings, alert_subject, body):
        channels.append("gmail_smtp")
    return channels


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
            f"NYC Venues:      {venue_count} (Resy / Tock / OpenTable)",
            f"Active Watches:  {active_watches} rolling date watches",
            f"Reminder Stages: {stages} (grace={settings.reminder_grace_seconds}s)",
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
                    "Mode: strictly human-in-the-loop (countdowns, 1-tap deep links, read-only IMAP Notify relay)."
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

    channels: list[str] = []
    if settings.discord_webhook_url and _post_discord_webhook(settings.discord_webhook_url, discord_payload):
        channels.append("discord")
    if settings.email_address and settings.imap_password and _send_gmail_smtp(settings, subject, body):
        channels.append("gmail_smtp")
    return channels
