"""Unit tests for reservation-drop-watch (stdlib unittest)."""

from __future__ import annotations

import json
import tempfile
import unittest
from datetime import date, datetime, timezone
from email.message import EmailMessage
from pathlib import Path

from reservation_drop_watch.config import NY_TZ, parse_reminder_minutes
from reservation_drop_watch.db import ReservationStore
from reservation_drop_watch.imap_relay import parse_notify_email
from reservation_drop_watch.notifier import build_drop_reminder_messages
from reservation_drop_watch.venues import build_booking_deep_link, compute_drop_datetime_et, load_venues

REPO_ROOT = Path(__file__).resolve().parents[1]
VENUES_PATH = REPO_ROOT / "config" / "nyc_top_venues.json"


class VenueRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.venues = load_venues(VENUES_PATH)
        self.by_id = {v.venue_id: v for v in self.venues}

    def test_configured_nyc_venues_and_platforms(self) -> None:
        self.assertEqual(len(self.venues), 14)
        resy = [v for v in self.venues if v.platform == "resy"]
        tock = [v for v in self.venues if v.platform == "tock"]
        opentable = [v for v in self.venues if v.platform == "opentable"]
        doordash = [v for v in self.venues if v.platform == "doordash"]
        self.assertEqual(len(resy), 9)
        self.assertEqual(len(tock), 1)
        self.assertEqual(len(opentable), 2)
        self.assertEqual(len(doordash), 2)
        for added in ("the-eighty-six", "the-corner-store", "via-carota", "san-sabino"):
            self.assertIn(added, self.by_id)
        for removed in ("monkey-bar", "carbone", "tatiana", "per-se"):
            self.assertNotIn(removed, self.by_id)

    def test_rolling_and_monthly_release_rules_in_america_new_york(self) -> None:
        # 4 Charles Prime Rib: 21d 9am ET
        drop_4c = compute_drop_datetime_et(self.by_id["4-charles-prime-rib"], date(2026, 7, 25))
        self.assertEqual(drop_4c.date(), date(2026, 7, 4))
        self.assertEqual((drop_4c.hour, drop_4c.minute), (9, 0))
        self.assertEqual(drop_4c.utcoffset().total_seconds(), -4 * 3600)  # EDT in July

        # The Eighty Six: 14d 9am ET
        drop_86 = compute_drop_datetime_et(self.by_id["the-eighty-six"], date(2026, 7, 18))
        self.assertEqual(drop_86.date(), date(2026, 7, 4))
        self.assertEqual((drop_86.hour, drop_86.minute), (9, 0))

        # I Sodi: 14d 12am ET (EST in January)
        drop_isodi = compute_drop_datetime_et(self.by_id["i-sodi"], date(2026, 1, 20))
        self.assertEqual(drop_isodi.date(), date(2026, 1, 6))
        self.assertEqual((drop_isodi.hour, drop_isodi.minute), (0, 0))
        self.assertEqual(drop_isodi.utcoffset().total_seconds(), -5 * 3600)

        # Atomix: 1st of prior month 3pm ET
        drop_atomix = compute_drop_datetime_et(self.by_id["atomix"], date(2026, 8, 18))
        self.assertEqual(drop_atomix.date(), date(2026, 7, 1))
        self.assertEqual((drop_atomix.hour, drop_atomix.minute), (15, 0))

        # Keens Steakhouse: 30d 12am ET
        drop_keens = compute_drop_datetime_et(self.by_id["keens-steakhouse"], date(2026, 7, 31))
        self.assertEqual(drop_keens.date(), date(2026, 7, 1))
        self.assertEqual((drop_keens.hour, drop_keens.minute), (0, 0))

    def test_prefilled_booking_deep_links(self) -> None:
        d = date(2026, 8, 15)
        resy_url = build_booking_deep_link(self.by_id["torrisi"], d, party_size=2, earliest_time="17:30")
        self.assertEqual(resy_url, "https://resy.com/cities/ny/torrisi?date=2026-08-15&seats=2")

        tock_url = build_booking_deep_link(self.by_id["atomix"], d, party_size=2, earliest_time="17:30")
        self.assertIn("https://www.exploretock.com/atomixnyc/search?", tock_url)
        self.assertIn("date=2026-08-15", tock_url)

        ot_url = build_booking_deep_link(self.by_id["keens-steakhouse"], d, party_size=2, earliest_time="17:30")
        self.assertIn("https://www.opentable.com/r/keens-steakhouse-new-york?", ot_url)

        dd_url = build_booking_deep_link(self.by_id["the-eighty-six"], d, party_size=2, earliest_time="17:30")
        self.assertEqual(dd_url, "https://www.the86.nyc/")


class RollingWatchAndReminderTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "reservations.db"
        self.store = ReservationStore(self.db_path)
        self.venues = load_venues(VENUES_PATH)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_sync_rolling_watches_and_pruning(self) -> None:
        day1 = datetime(2026, 7, 1, 14, 0, tzinfo=timezone.utc)
        summary1 = self.store.sync_rolling_watches(
            venues=self.venues,
            days=31,
            party_size=2,
            earliest_time="17:30",
            latest_time="21:30",
            now_utc=day1,
        )
        # 32 dates (today + 31 days) * 14 venues = 448 watches
        self.assertEqual(summary1["upserted"], 32 * 14)
        self.assertEqual(summary1["total_active"], 32 * 14)
        self.assertEqual(summary1["pruned"], 0)

        # Advance 3 days -> 3 * 14 = 42 past watches pruned
        day4 = datetime(2026, 7, 4, 14, 0, tzinfo=timezone.utc)
        summary2 = self.store.sync_rolling_watches(
            venues=self.venues,
            days=31,
            party_size=2,
            earliest_time="17:30",
            latest_time="21:30",
            now_utc=day4,
        )
        self.assertEqual(summary2["pruned"], 3 * 14)
        self.assertEqual(summary2["total_active"], 32 * 14)

    def test_staged_reminders_with_cron_jitter_grace_and_dedup(self) -> None:
        base_et = datetime(2026, 7, 4, 8, 43, 0, tzinfo=NY_TZ)
        base_utc = base_et.astimezone(timezone.utc)
        self.store.sync_rolling_watches(
            venues=self.venues,
            days=31,
            party_size=2,
            earliest_time="17:30",
            latest_time="21:30",
            now_utc=base_utc,
        )

        due = self.store.find_due_reminders(
            reminder_minutes=parse_reminder_minutes("20,10"),
            grace_seconds=600,
            now_utc=base_utc,
        )
        venue_ids_due = {r.watch.venue_id for r in due}
        # Venues dropping at 9:00 AM ET: 4 Charles, The Eighty Six, San Sabino, Don Angie, Semma, L'Artusi
        self.assertEqual(
            venue_ids_due,
            {"4-charles-prime-rib", "the-eighty-six", "san-sabino", "don-angie", "semma", "l-artusi"},
        )
        self.assertTrue(all(r.stage_minutes == 20 for r in due))

        for rem in due:
            subj, body, payload = build_drop_reminder_messages(rem)
            self.assertIn("T-20m", subj)
            json.dumps(payload)
            self.store.mark_reminder_sent(rem.watch.watch_id, rem.stage_minutes, ["discord"], now_utc=base_utc)

        due_again = self.store.find_due_reminders(
            reminder_minutes=(20, 10),
            grace_seconds=600,
            now_utc=datetime(2026, 7, 4, 8, 44, 0, tzinfo=NY_TZ).astimezone(timezone.utc),
        )
        self.assertEqual(len(due_again), 0)

        due_t10 = self.store.find_due_reminders(
            reminder_minutes=(20, 10),
            grace_seconds=600,
            now_utc=datetime(2026, 7, 4, 8, 52, 0, tzinfo=NY_TZ).astimezone(timezone.utc),
        )
        self.assertEqual(len(due_t10), 6)
        self.assertTrue(all(r.stage_minutes == 10 for r in due_t10))

    def test_notify_imap_parser_resy_tock_doordash(self) -> None:
        resy_msg = EmailMessage()
        resy_msg["Message-ID"] = "<notify-resy-1@resy.com>"
        resy_msg["From"] = "Resy Notify <notify@resy.com>"
        resy_msg["Subject"] = "A table is available at 4 Charles Prime Rib on July 18, 2026"
        resy_msg.set_content(
            "Good news! A table for 2 just opened at 4 Charles Prime Rib. "
            "Book now: https://resy.com/cities/ny/4-charles-prime-rib?date=2026-07-18&seats=2"
        )
        parsed = parse_notify_email(resy_msg, self.venues, reference_date=date(2026, 7, 4))
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.platform, "resy")
        self.assertEqual(parsed.venue.venue_id, "4-charles-prime-rib")

        dd_msg = EmailMessage()
        dd_msg["Message-ID"] = "<notify-dd-1@doordash.com>"
        dd_msg["From"] = "DoorDash Reservations <no-reply@doordash.com>"
        dd_msg["Subject"] = "Table available at The Eighty Six for 2026-07-18"
        dd_msg.set_content("A table just opened at The Eighty Six.")
        parsed_dd = parse_notify_email(dd_msg, self.venues, reference_date=date(2026, 7, 4))
        self.assertIsNotNone(parsed_dd)
        assert parsed_dd is not None
        self.assertEqual(parsed_dd.venue.venue_id, "the-eighty-six")


if __name__ == "__main__":
    unittest.main()
