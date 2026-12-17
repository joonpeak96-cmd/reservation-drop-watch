"""Command-line interface for reservation-drop-watch."""

from __future__ import annotations

import argparse
import json
import sys
import time
from datetime import date
from pathlib import Path

from .config import Settings, now_et
from .db import ReservationStore
from .discord_intake import poll_discord_commands, post_rules_to_discord
from .imap_relay import poll_gmail_imap_readonly
from .link_audit import run_daily_link_audit
from .notifier import send_daily_drop_digest, send_drop_reminder, send_test_alert
from .venues import build_party_deep_links, load_venues


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="reservation-drop-watch",
        description="Human-in-the-loop NYC restaurant reservation drop & Notify watcher.",
    )
    parser.add_argument("--db", type=Path, default=None, help="Path to SQLite database")
    parser.add_argument("--venues", type=Path, default=None, help="Path to config/nyc_top_venues.json")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init-db", help="Initialize SQLite database schema")
    sub.add_parser("list-venues", help="List all configured NYC restaurants and release rules")

    sync_p = sub.add_parser(
        "sync-rolling-watches",
        help="Auto-watch every dining date in the next N days across all venues and prune past dates",
    )
    sync_p.add_argument("--days", type=int, default=31, help="Days ahead to watch (default: 31)")
    sync_p.add_argument("--party", type=int, default=2, help="Party size (default: 2)")
    sync_p.add_argument("--earliest", default="18:00", help="Earliest preferred dining time HH:MM (default: 18:00)")
    sync_p.add_argument("--latest", default="21:00", help="Latest preferred dining time HH:MM (default: 21:00)")

    upcoming_p = sub.add_parser("upcoming-drops", help="Show the next upcoming reservation drops")
    upcoming_p.add_argument("--limit", type=int, default=15, help="Number of upcoming drops to show")

    tick_p = sub.add_parser("tick", help="Check and fire due staged drop reminders")
    tick_p.add_argument("--dry-run", action="store_true", help="Report due reminders without sending alerts")

    sub.add_parser("poll-imap", help="Poll Gmail IMAP read-only (UID high-water + header-first) for cancellation/Notify emails")
    digest_p = sub.add_parser("daily-digest", help="Post today's NYC reservation drops cheat-sheet (deduped once per ET day)")
    digest_p.add_argument("--force", action="store_true", help="Send even if already posted today")
    cycle_p = sub.add_parser("run-cycle", help="Run full single-process cycle: sync, tick, morning digest, IMAP & prune")
    cycle_p.add_argument("--days", type=int, default=31, help="Days ahead to watch (default: 31)")
    cycle_p.add_argument("--party", type=int, default=2, help="Primary watch party size (default: 2)")
    cycle_p.add_argument("--earliest", default="18:00", help="Earliest dining time HH:MM (default: 18:00)")
    cycle_p.add_argument("--latest", default="21:00", help="Latest dining time HH:MM (default: 21:00)")
    audit_p = sub.add_parser("audit-links", help="Audit all venue booking links for dead URLs or platform switches")
    audit_p.add_argument("--offline", action="store_true", help="Only check platform host rules without HTTP calls")
    audit_p.add_argument("--no-notify", action="store_true", help="Do not send Discord/Gmail alerts on failure")
    sub.add_parser("poll-discord", help="Poll Discord channel for !add/!remove/!list/!rules commands")
    sub.add_parser("post-rules", help="Post formatted bot rules & commands card into Discord channel")
    sub.add_parser("send-test-alert", help="Send a live verification alert to Discord and Gmail SMTP")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    settings = Settings.from_env(db_path=args.db, venues_path=args.venues)
    venues = load_venues(settings.venues_path)

    with ReservationStore(settings.db_path) as store:
        if args.command == "init-db":
            print(f"Initialized database at {settings.db_path}")
            return 0

        if args.command == "list-venues":
            for v in venues:
                print(
                    f"{v.venue_id:22s} | {v.platform.upper():9s} | "
                    f"{v.describe_rule():34s} | {v.name} ({v.neighborhood})"
                )
            print(f"\nTotal configured NYC venues: {len(venues)}")
            return 0

        if args.command == "sync-rolling-watches":
            summary = store.sync_rolling_watches(
                venues=venues,
                days=args.days,
                party_size=args.party,
                earliest_time=args.earliest,
                latest_time=args.latest,
            )
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "upcoming-drops":
            upcoming = store.list_upcoming_drops(limit=args.limit)
            for w in upcoming:
                print(
                    f"{w.drop_at_et:24s} | {w.platform.upper():9s} | "
                    f"{w.venue_name:22s} | Dine {w.dining_date} (p{w.party_size}) | {w.booking_url}"
                )
            return 0

        if args.command == "tick":
            venues_by_id = {v.venue_id: v for v in venues}
            top_ids = {v.venue_id for v in venues if v.is_top_priority}
            due = store.find_due_reminders(
                reminder_minutes=settings.reminder_minutes,
                grace_seconds=settings.reminder_grace_seconds,
                top_priority_venue_ids=top_ids,
            )
            sent_count = 0
            details: list[dict] = []
            for rem in due:
                venue_rule = venues_by_id.get(rem.watch.venue_id)
                is_top = bool(venue_rule and venue_rule.is_top_priority)
                party_links = (
                    build_party_deep_links(
                        venue=venue_rule,
                        dining_date=date.fromisoformat(rem.watch.dining_date),
                        party_sizes=settings.party_sizes,
                        earliest_time=rem.watch.earliest_time,
                    )
                    if venue_rule
                    else {rem.watch.party_size: rem.watch.booking_url}
                )
                channels: list[str] = []
                if not args.dry_run:
                    channels = send_drop_reminder(
                        settings,
                        rem,
                        party_links=party_links,
                        is_top_priority=is_top,
                    )
                    if channels:
                        store.mark_reminder_sent(rem.watch.watch_id, rem.stage_minutes, channels)
                        sent_count += 1
                details.append(
                    {
                        "watch_id": rem.watch.watch_id,
                        "venue": rem.watch.venue_name,
                        "top_priority": is_top,
                        "dining_date": rem.watch.dining_date,
                        "stage_minutes": rem.stage_minutes,
                        "drop_at_et": rem.watch.drop_at_et,
                        "party_links": party_links,
                        "channels": channels,
                    }
                )
            print(
                json.dumps(
                    {
                        "due_count": len(due),
                        "sent_count": sent_count,
                        "dry_run": args.dry_run,
                        "reminders": details,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "poll-imap":
            summary = poll_gmail_imap_readonly(settings, store, venues)
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "daily-digest":
            today_et = now_et().date()
            today_iso = today_et.isoformat()
            if not args.force and store.get_meta("last_digest_date_et") == today_iso:
                print(json.dumps({"skipped": True, "reason": "already_sent_today", "date_et": today_iso}, indent=2))
                return 0
            drops_today = store.list_drops_for_et_date(today_et)
            venues_by_id = {v.venue_id: v for v in venues}
            top_ids = {v.venue_id for v in venues if v.is_top_priority}
            party_links_by_watch = {
                w.watch_id: build_party_deep_links(
                    venue=venues_by_id[w.venue_id],
                    dining_date=date.fromisoformat(w.dining_date),
                    party_sizes=settings.party_sizes,
                    earliest_time=w.earliest_time,
                )
                for w in drops_today
                if w.venue_id in venues_by_id
            }
            channels = send_daily_drop_digest(
                settings=settings,
                target_et_date=today_et,
                drops=drops_today,
                top_priority_venue_ids=top_ids,
                party_links_by_watch=party_links_by_watch,
            )
            if channels:
                store.set_meta("last_digest_date_et", today_iso)
            print(
                json.dumps(
                    {
                        "skipped": False,
                        "date_et": today_iso,
                        "drops_today": len(drops_today),
                        "channels": channels,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "run-cycle":
            t0 = time.monotonic()
            sync_summary = store.sync_rolling_watches(
                venues=venues,
                days=args.days,
                party_size=args.party,
                earliest_time=args.earliest,
                latest_time=args.latest,
            )

            venues_by_id = {v.venue_id: v for v in venues}
            top_ids = {v.venue_id for v in venues if v.is_top_priority}
            due = store.find_due_reminders(
                reminder_minutes=settings.reminder_minutes,
                grace_seconds=settings.reminder_grace_seconds,
                top_priority_venue_ids=top_ids,
            )
            sent_count = 0
            for rem in due:
                venue_rule = venues_by_id.get(rem.watch.venue_id)
                is_top = bool(venue_rule and venue_rule.is_top_priority)
                party_links = (
                    build_party_deep_links(
                        venue=venue_rule,
                        dining_date=date.fromisoformat(rem.watch.dining_date),
                        party_sizes=settings.party_sizes,
                        earliest_time=rem.watch.earliest_time,
                    )
                    if venue_rule
                    else {rem.watch.party_size: rem.watch.booking_url}
                )
                channels = send_drop_reminder(settings, rem, party_links=party_links, is_top_priority=is_top)
                if channels:
                    store.mark_reminder_sent(rem.watch.watch_id, rem.stage_minutes, channels)
                    sent_count += 1

            # Once-per-day morning cheat sheet between 7:00 AM and 8:55 AM ET
            current_et = now_et()
            today_iso = current_et.date().isoformat()
            digest_summary: dict[str, object] = {"skipped": True}
            if (7, 0) <= (current_et.hour, current_et.minute) <= (8, 55):
                if store.get_meta("last_digest_date_et") != today_iso:
                    drops_today = store.list_drops_for_et_date(current_et.date())
                    if drops_today:
                        party_links_by_watch = {
                            w.watch_id: build_party_deep_links(
                                venue=venues_by_id[w.venue_id],
                                dining_date=date.fromisoformat(w.dining_date),
                                party_sizes=settings.party_sizes,
                                earliest_time=w.earliest_time,
                            )
                            for w in drops_today
                            if w.venue_id in venues_by_id
                        }
                        d_channels = send_daily_drop_digest(
                            settings=settings,
                            target_et_date=current_et.date(),
                            drops=drops_today,
                            top_priority_venue_ids=top_ids,
                            party_links_by_watch=party_links_by_watch,
                        )
                        if d_channels:
                            store.set_meta("last_digest_date_et", today_iso)
                        digest_summary = {
                            "skipped": False,
                            "drops_today": len(drops_today),
                            "channels": d_channels,
                        }

            t_imap = time.monotonic()
            try:
                imap_summary: dict[str, object] = poll_gmail_imap_readonly(settings, store, venues)
            except Exception as exc:
                print(f"Warning: IMAP poll failed: {exc}", file=sys.stderr)
                imap_summary = {"error": str(exc)}
            imap_sec = round(time.monotonic() - t_imap, 2)

            pruned = store.prune_old_records(retention_days=30)
            print(
                json.dumps(
                    {
                        "duration_seconds": round(time.monotonic() - t0, 2),
                        "imap_seconds": imap_sec,
                        "sync": sync_summary,
                        "tick": {"due_count": len(due), "sent_count": sent_count},
                        "daily_digest": digest_summary,
                        "imap": imap_summary,
                        "pruned": pruned,
                    },
                    indent=2,
                )
            )
            return 0

        if args.command == "audit-links":
            summary = run_daily_link_audit(
                settings=settings,
                venues=venues,
                check_live=not args.offline,
                notify_on_issues=not args.no_notify,
            )
            print(json.dumps(summary, indent=2))
            return 0 if summary["issues_found"] == 0 else 2

        if args.command == "poll-discord":
            summary = poll_discord_commands(settings=settings, store=store)
            print(json.dumps(summary, indent=2))
            return 0

        if args.command == "post-rules":
            ok = post_rules_to_discord(settings=settings, venues=venues)
            print(json.dumps({"posted": ok, "venue_count": len(venues)}, indent=2))
            return 0 if ok else 1

        if args.command == "send-test-alert":
            watches = store.list_watches()
            upcoming = store.list_upcoming_drops(limit=1)
            next_drop = (
                f"{upcoming[0].venue_name} ({upcoming[0].platform.upper()}) — "
                f"Dining {upcoming[0].dining_date} drops {upcoming[0].drop_at_et}"
                if upcoming
                else "No upcoming drops synced yet"
            )
            channels = send_test_alert(
                settings=settings,
                venue_count=len(venues),
                active_watches=len(watches),
                next_drop_summary=next_drop,
            )
            print(
                json.dumps(
                    {
                        "test_alert_channels": channels,
                        "venue_count": len(venues),
                        "active_watches": len(watches),
                    },
                    indent=2,
                )
            )
            if not channels:
                print(
                    "Warning: no alert channels configured (set RES_DISCORD_WEBHOOK_URL and/or EMAIL_ADDRESS + IMAP_PASSWORD)",
                    file=sys.stderr,
                )
                return 1
            return 0

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
