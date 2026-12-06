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

    def test_14_nyc_venues_present_with_expected_platforms(self) -> None:
        self.assertEqual(len(self.venues), 14)
        resy = [v for v in self.venues if v.platform == "resy"]
        tock = [v for v in self.venues if v.platform == "tock"]
        opentable = [v for v in self.venues if v.platform == "opentable"]
        self.assertEqual(len(resy), 11)
        self.assertEqual(len(tock), 2)
        self.assertEqual(len(opentable), 1)

    def test_rolling_and_monthly_release_rules_in_america_new_york(self) -> None:
        # 4 Charles Prime Rib: 21d 9am ET
        drop_4c = compute_drop_datetime_et(self.by_id["4-charles-prime-rib"], date(2026, 7, 25))
        self.assertEqual(drop_4c.date(), date(2026, 7, 4))
        self.assertEqual((drop_4c.hour, drop_4c.minute), (9, 0))
        self.assertEqual(drop_4c.utcoffset().total_seconds(), -4 * 3600)  # EDT in July

        # I Sodi: 14d 12am ET (EST in January)
        drop_isodi = compute_drop_datetime_et(self.by_id["i-sodi"], date(2026, 1, 20))
        self.assertEqual(drop_isodi.date(), date(2026, 1, 6))
        self.assertEqual((drop_isodi.hour, drop_isodi.minute), (0, 0))
        self.assertEqual(drop_isodi.utcoffset().total_seconds(), -5 * 3600)  # EST in Jan

        # Tatiana: 28d 12pm ET
        drop_tatiana = compute_drop_datetime_et(self.by_id["tatiana"], date(2026, 8, 29))
        self.assertEqual(drop_tatiana.date(), date(2026, 8, 1))
        self.assertEqual((drop_tatiana.hour, drop_tatiana.minute), (12, 0))

        # Atomix: 1st of prior month 3pm ET
        drop_atomix = compute_drop_datetime_et(self.by_id["atomix"], date(2026, 8, 18))
        self.assertEqual(drop_atomix.date(), date(2026, 7, 1))
        self.assertEqual((drop_atomix.hour, drop_atomix.minute), (15, 0))

        # Per Se: 1st of prior month 10am ET (cross-year wrap: Jan dining drops Dec 1)
        drop_perse = compute_drop_datetime_et(self.by_id["per-se"], date(2027, 1, 15))
        self.assertEqual(drop_perse.date(), date(2026, 12, 1))
        self.assertEqual((drop_perse.hour, drop_perse.minute), (10, 0))

        # Keens Steakhouse: 30d 12am ET
        drop_keens = compute_drop_datetime_et(self.by_id["keens-steakhouse"], date(2026, 7, 31))
        self.assertEqual(drop_keens.date(), date(2026, 7, 1))
        self.assertEqual((drop_keens.hour, drop_keens.minute), (0, 0))

    def test_prefilled_booking_deep_links(self) -> None:
        d = date(2026, 8, 15)
        resy_url = build_booking_deep_link(self.by_id["carbone"], d, party_size=2, earliest_time="17:30")
        self.assertEqual(resy_url, "https://resy.com/cities/ny/carbone?date=2026-08-15&seats=2")

        tock_url = build_booking_deep_link(self.by_id["atomix"], d, party_size=2, earliest_time="17:30")
        self.assertIn("https://www.exploretock.com/atomixnyc/search?", tock_url)
        self.assertIn("date=2026-08-15", tock_url)
        self.assertIn("size=2", tock_url)

        ot_url = build_booking_deep_link(self.by_id["keens-steakhouse"], d, party_size=2, earliest_time="17:30")
        self.assertIn("https://www.opentable.com/r/keens-steakhouse-new-york?", ot_url)
        self.assertIn("covers=2", ot_url)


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
        # Sync on July 4, 2026 morning ET
        base_et = datetime(2026, 7, 4, 8, 43, 0, tzinfo=NY_TZ)  # 17 minutes before 9:00 AM ET drop!
        base_utc = base_et.astimezone(timezone.utc)
        self.store.sync_rolling_watches(
            venues=self.venues,
            days=31,
            party_size=2,
            earliest_time="17:30",
            latest_time="21:30",
            now_utc=base_utc,
        )

        # T-20m reminder targets 8:40 AM ET; at 8:43 AM ET (+180s cron jitter), within 600s grace window!
        due = self.store.find_due_reminders(
            reminder_minutes=parse_reminder_minutes("20,10"),
            grace_seconds=600,
            now_utc=base_utc,
        )
        venue_ids_due = {r.watch.venue_id for r in due}
        # Venues dropping at 9:00 AM ET: 4 Charles (21d), Monkey Bar (21d), Don Angie (7d), Semma (15d), L'Artusi (14d)
        self.assertEqual(
            venue_ids_due,
            {"4-charles-prime-rib", "monkey-bar", "don-angie", "semma", "l-artusi"},
        )
        self.assertTrue(all(r.stage_minutes == 20 for r in due))

        # Verify message formatting & mark sent
        for rem in due:
            subj, body, payload = build_drop_reminder_messages(rem)
            self.assertIn("T-20m", subj)
            self.assertIn("https://resy.com/", body)
            json.dumps(payload)
            self.store.mark_reminder_sent(rem.watch.watch_id, rem.stage_minutes, ["discord"], now_utc=base_utc)

        # Re-running 1 minute later must not double-fire T-20m
        due_again = self.store.find_due_reminders(
            reminder_minutes=(20, 10),
            grace_seconds=600,
            now_utc=datetime(2026, 7, 4, 8, 44, 0, tzinfo=NY_TZ).astimezone(timezone.utc),
        )
        self.assertEqual(len(due_again), 0)

        # At 8:52 AM ET (within grace of T-10m at 8:50 AM ET), T-10m stage fires cleanly
        due_t10 = self.store.find_due_reminders(
            reminder_minutes=(20, 10),
            grace_seconds=600,
            now_utc=datetime(2026, 7, 4, 8, 52, 0, tzinfo=NY_TZ).astimezone(timezone.utc),
        )
        self.assertEqual(len(due_t10), 5)
        self.assertTrue(all(r.stage_minutes == 10 for r in due_t10))

    def test_notify_imap_parser_resy_tock_opentable(self) -> None:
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
        self.assertEqual(parsed.dining_date, "2026-07-18")

        tock_msg = EmailMessage()
        tock_msg["Message-ID"] = "<notify-tock-1@exploretock.com>"
        tock_msg["From"] = "Tock Waitlist <notifications@exploretock.com>"
        tock_msg["Subject"] = "Waitlist spot available at Atomix for 2026-08-12"
        tock_msg.set_content("A reservation is available for you at Atomix.")
        parsed_tock = parse_notify_email(tock_msg, self.venues, reference_date=date(2026, 7, 4))
        self.assertIsNotNone(parsed_tock)
        assert parsed_tock is not None
        self.assertEqual(parsed_tock.venue.venue_id, "atomix")

        # Spoofed/non-platform sender rejected
        spoof = EmailMessage()
        spoof["From"] = "Alerts <spam@example.com>"
        spoof["Subject"] = "Table available at Carbone!"
        spoof.set_content("Click here!")
        self.assertIsNone(parse_notify_email(spoof, self.venues))


if __name__ == "__main__":
    unittest.main()
