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
from reservation_drop_watch.discord_intake import (
    apply_discord_messages,
    build_rules_embed_payload,
    parse_add_command,
)
from reservation_drop_watch.imap_relay import parse_notify_email
from reservation_drop_watch.link_audit import audit_venue_link
from reservation_drop_watch.notifier import build_drop_reminder_messages
from reservation_drop_watch.venues import (
    VenueRule,
    build_booking_deep_link,
    build_party_deep_links,
    compute_drop_datetime_et,
    load_venues,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
VENUES_PATH = REPO_ROOT / "config" / "nyc_top_venues.json"


class VenueRulesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.venues = load_venues(VENUES_PATH)
        self.by_id = {v.venue_id: v for v in self.venues}

    def test_configured_nyc_venues_and_platforms(self) -> None:
        self.assertEqual(len(self.venues), 20)
        resy = [v for v in self.venues if v.platform == "resy"]
        tock = [v for v in self.venues if v.platform == "tock"]
        opentable = [v for v in self.venues if v.platform == "opentable"]
        sevenrooms = [v for v in self.venues if v.platform == "sevenrooms"]
        doordash = [v for v in self.venues if v.platform == "doordash"]
        self.assertEqual(len(resy), 11)
        self.assertEqual(len(tock), 1)
        self.assertEqual(len(opentable), 3)
        self.assertEqual(len(sevenrooms), 1)
        self.assertEqual(len(doordash), 4)

        # 4 Charles Prime Rib MUST be TOP PRIORITY
        self.assertTrue(self.by_id["4-charles-prime-rib"].is_top_priority)
        self.assertFalse(self.by_id["torrisi"].is_top_priority)

        for added in (
            "cafe-charmant",
            "oresh",
            "una-pizza-napoletana",
            "the-four-horsemen",
            "the-eighty-six",
            "the-corner-store",
            "via-carota",
            "san-sabino",
            "strakers-nyc",
            "ambassadors-clubhouse",
        ):
            self.assertIn(added, self.by_id)
        for removed in ("monkey-bar", "carbone", "tatiana", "per-se"):
            self.assertNotIn(removed, self.by_id)

    def test_release_rules_in_america_new_york(self) -> None:
        # 4 Charles Prime Rib: 21d 9am ET
        drop_4c = compute_drop_datetime_et(self.by_id["4-charles-prime-rib"], date(2026, 7, 25))
        self.assertEqual(drop_4c.date(), date(2026, 7, 4))
        self.assertEqual((drop_4c.hour, drop_4c.minute), (9, 0))

        # Cafe Charmant: 7d 9am ET
        drop_cc = compute_drop_datetime_et(self.by_id["cafe-charmant"], date(2026, 7, 11))
        self.assertEqual(drop_cc.date(), date(2026, 7, 4))
        self.assertEqual((drop_cc.hour, drop_cc.minute), (9, 0))

        # Or'esh: 7d 10am ET
        drop_oresh = compute_drop_datetime_et(self.by_id["oresh"], date(2026, 7, 11))
        self.assertEqual(drop_oresh.date(), date(2026, 7, 4))
        self.assertEqual((drop_oresh.hour, drop_oresh.minute), (10, 0))

        # The Four Horsemen: 30d 7am ET
        drop_4h = compute_drop_datetime_et(self.by_id["the-four-horsemen"], date(2026, 8, 3))
        self.assertEqual(drop_4h.date(), date(2026, 7, 4))
        self.assertEqual((drop_4h.hour, drop_4h.minute), (7, 0))

        # Ambassadors Clubhouse: semi-monthly (1st & 15th @ 12am ET)
        drop_amb = compute_drop_datetime_et(self.by_id["ambassadors-clubhouse"], date(2026, 7, 24))
        self.assertEqual(drop_amb.date(), date(2026, 7, 15))
        self.assertEqual((drop_amb.hour, drop_amb.minute), (0, 0))

    def test_prefilled_booking_deep_links_and_audit(self) -> None:
        d = date(2026, 8, 15)
        resy_multi = build_party_deep_links(self.by_id["4-charles-prime-rib"], d, (2, 4, 6), "18:00")
        self.assertEqual(
            resy_multi[2],
            "https://resy.com/cities/new-york-ny/venues/4-charles-prime-rib?date=2026-08-15&seats=2",
        )
        self.assertEqual(
            resy_multi[6],
            "https://resy.com/cities/new-york-ny/venues/4-charles-prime-rib?date=2026-08-15&seats=6",
        )
        self.assertIn("https://www.doordash.com/reservations/r/cafecharmant?", build_booking_deep_link(self.by_id["cafe-charmant"], d))
        self.assertIn("https://www.doordash.com/reservations/r/450wbroadway?", build_booking_deep_link(self.by_id["oresh"], d))
        self.assertIn("https://www.opentable.com/r/una-pizza-napoletana-new-york?", build_booking_deep_link(self.by_id["una-pizza-napoletana"], d))
        self.assertIn("https://resy.com/cities/new-york-ny/venues/the-four-horsemen?", build_booking_deep_link(self.by_id["the-four-horsemen"], d))

        # Offline link audit MUST pass for all 20 venues (zero restaurant homepages!)
        for v in self.venues:
            audit_res = audit_venue_link(v, target_date=d, check_live=False)
            self.assertTrue(audit_res.ok, f"Audit failed for {v.venue_id}: {audit_res.issues}")

        # Live link audit catches 404 dead links and platform drift cleanly
        dead_res = audit_venue_link(
            self.by_id["torrisi"],
            target_date=d,
            check_live=True,
            url_checker=lambda u: (404, u),
            html_fetcher=lambda _u: "<a href='https://resy.com/cities/new-york-ny/venues/torrisi'>Book</a>",
        )
        self.assertFalse(dead_res.ok)
        self.assertTrue(any("404" in i for i in dead_res.issues))

        drift_res = audit_venue_link(
            VenueRule("demo", "Demo", "NYC", "resy", "demo", "rolling_days", 9, 0, 14, website_url="https://demo.example"),
            target_date=d,
            check_live=True,
            url_checker=lambda u: (200, u),
            html_fetcher=lambda _u: "<a href='https://www.opentable.com/r/demo-ny'>Reserve</a>",
        )
        self.assertFalse(drift_res.ok)
        self.assertTrue(any("platform switch" in i.lower() for i in drift_res.issues))


class PriorityAndCancellationImapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmpdir.name) / "reservations.db"
        self.store = ReservationStore(self.db_path)
        self.venues = load_venues(VENUES_PATH)

    def tearDown(self) -> None:
        self.store.close()
        self.tmpdir.cleanup()

    def test_top_priority_4_charles_sorted_first_with_t5m_stage_and_urgent_alert(self) -> None:
        base_et = datetime(2026, 7, 4, 8, 56, 0, tzinfo=NY_TZ)  # 4 minutes before 9:00 AM ET drop!
        base_utc = base_et.astimezone(timezone.utc)
        self.store.sync_rolling_watches(self.venues, days=31, party_size=2, earliest_time="18:00", latest_time="21:00", now_utc=base_utc)

        top_ids = {v.venue_id for v in self.venues if v.is_top_priority}
        # Only 4 Charles Prime Rib gets the extra T-5m stage at 8:56 AM ET (8:55 AM + 60s)!
        due = self.store.find_due_reminders(
            reminder_minutes=parse_reminder_minutes("90,20,10"),
            grace_seconds=600,
            now_utc=base_utc,
            top_priority_venue_ids=top_ids,
        )
        # Filter to stage == 5: must be ONLY 4 Charles Prime Rib and appear FIRST
        t5 = [r for r in due if r.stage_minutes == 5]
        self.assertEqual(len(t5), 1)
        self.assertEqual(t5[0].watch.venue_id, "4-charles-prime-rib")
        self.assertEqual(due[0].watch.venue_id, "4-charles-prime-rib")

        subj, body, payload = build_drop_reminder_messages(t5[0], is_top_priority=True)
        self.assertIn("[TOP PRIORITY]", subj)
        self.assertIn("@here", payload["content"])
        json.dumps(payload)

    def test_imap_flags_only_real_cancellations_and_ignores_own_resy_confirmations_and_self_emails(self) -> None:
        # 1) Real Resy Notify cancellation opening at 7:30 PM -> FLAGGED!
        real_cancel = EmailMessage()
        real_cancel["Message-ID"] = "<notify-resy-open@resy.com>"
        real_cancel["From"] = "Resy Notify <notify@resy.com>"
        real_cancel["Subject"] = "Resy Notify: A table is available at 4 Charles Prime Rib on July 18, 2026 at 7:30 PM"
        real_cancel.set_content("A table for 2 just opened at 4 Charles Prime Rib at 7:30 PM.")
        parsed = parse_notify_email(
            real_cancel,
            self.venues,
            reference_date=date(2026, 7, 4),
            earliest_time="18:00",
            latest_time="21:00",
            own_email_address="me@example.com",
        )
        self.assertIsNotNone(parsed)
        assert parsed is not None
        self.assertEqual(parsed.venue.venue_id, "4-charles-prime-rib")
        self.assertTrue(parsed.venue.is_top_priority)

        # 2) User's OWN Resy confirmation email -> IGNORED!
        own_confirm = EmailMessage()
        own_confirm["Message-ID"] = "<resy-confirm@resy.com>"
        own_confirm["From"] = "Resy <no-reply@resy.com>"
        own_confirm["Subject"] = "Your reservation at 4 Charles Prime Rib is confirmed!"
        own_confirm.set_content("Your reservation is confirmed for July 18 at 7:30 PM. We look forward to seeing you.")
        self.assertIsNone(
            parse_notify_email(own_confirm, self.venues, own_email_address="me@example.com")
        )

        # 3) User's OWN self-sent alert email (from own_email_address) -> IGNORED!
        self_sent = EmailMessage()
        self_sent["Message-ID"] = "<self-alert@gmail.com>"
        self_sent["From"] = "me@example.com"
        self_sent["Subject"] = "[DROP IN T-10m] 4 Charles Prime Rib (RESY) — Dining 2026-07-18"
        self_sent.set_content("A table is available soon at 4 Charles Prime Rib.")
        self.assertIsNone(
            parse_notify_email(self_sent, self.venues, own_email_address="me@example.com")
        )

        # 4) User canceling their OWN booking receipt -> IGNORED!
        own_cancel = EmailMessage()
        own_cancel["Message-ID"] = "<resy-own-cancel@resy.com>"
        own_cancel["From"] = "Resy <no-reply@resy.com>"
        own_cancel["Subject"] = "Your reservation at Torrisi has been canceled"
        own_cancel.set_content("You canceled your reservation at Torrisi for 7:00 PM.")
        self.assertIsNone(
            parse_notify_email(own_cancel, self.venues, own_email_address="me@example.com")
        )

        # 5) DoorDash / SevenRooms Notify cancellation for Cafe Charmant -> FLAGGED!
        dd_open = EmailMessage()
        dd_open["Message-ID"] = "<dd-cc-1@doordash.com>"
        dd_open["From"] = "DoorDash Reservations <no-reply@doordash.com>"
        dd_open["Subject"] = "Table available at Cafe Charmant for 2026-07-18 at 7:00 PM"
        dd_open.set_content("A table just opened at Cafe Charmant at 7:00 PM.")
        parsed_cc = parse_notify_email(dd_open, self.venues, reference_date=date(2026, 7, 4), own_email_address="me@example.com")
        self.assertIsNotNone(parsed_cc)
        assert parsed_cc is not None
        self.assertEqual(parsed_cc.venue.venue_id, "cafe-charmant")

    def test_discord_intake_add_remove_and_rules_card(self) -> None:
        entry, _ = parse_add_command("!add https://resy.com/cities/new-york-ny/venues/cote")
        self.assertIsNotNone(entry)
        assert entry is not None
        self.assertEqual(entry["platform"], "resy")
        self.assertEqual(entry["slug"], "cote")

        tmp_venues = Path(self.tmpdir.name) / "venues.json"
        tmp_venues.write_text(VENUES_PATH.read_text(encoding="utf-8"), encoding="utf-8")
        msgs = [
            {"id": "10", "author": {"id": "u1", "bot": False}, "content": "!add Cote | resy | cote | 30d | 10:00"},
            {"id": "11", "author": {"id": "u2", "bot": False}, "content": "!remove Cote"},
            {"id": "12", "author": {"id": "u1", "bot": False}, "content": "!rules"},
        ]
        changed, replies = apply_discord_messages(msgs, tmp_venues, allowed_user_ids=("u1",), verify_live=False)
        self.assertTrue(changed)
        self.assertIn("Added **Cote**", replies[0])
        self.assertEqual(replies[1], "__POST_RULES__")  # u2 ignored by allowlist
        json.dumps(build_rules_embed_payload(self.venues))

    def test_efficiency_sync_skip_prime_badge_digest_and_nyc_audit(self) -> None:
        base_et = datetime(2026, 7, 4, 7, 30, 0, tzinfo=NY_TZ)
        base_utc = base_et.astimezone(timezone.utc)
        first = self.store.sync_rolling_watches(self.venues, days=31, party_size=2, now_utc=base_utc)
        self.assertFalse(first["skipped_unchanged"])
        second = self.store.sync_rolling_watches(self.venues, days=31, party_size=2, now_utc=base_utc)
        self.assertTrue(second["skipped_unchanged"])
        self.assertEqual(second["upserted"], 0)

        # Today's drop list for morning digest is populated
        drops_today = self.store.list_drops_for_et_date(date(2026, 7, 4))
        self.assertGreater(len(drops_today), 0)

        # Weekend prime badge appears for Saturday dining date (2026-07-25 is Saturday)
        sat_4c = [w for w in drops_today if w.venue_id == "4-charles-prime-rib" and w.dining_date == "2026-07-25"]
        self.assertEqual(len(sat_4c), 1)
        from reservation_drop_watch.db import DueReminder
        subj, body, _ = build_drop_reminder_messages(DueReminder(sat_4c[0], 10, 600), is_top_priority=True)
        self.assertIn("Sat, Jul 25, 2026 🔥 PRIME", subj)
        self.assertIn("Sat, Jul 25, 2026 🔥 PRIME", body)

        # Ambassadors Clubhouse website points to /nyc/ (not London)
        amb = next(v for v in self.venues if v.venue_id == "ambassadors-clubhouse")
        self.assertIn("/nyc/", amb.website_url)

        # DoorDash 200 with "Not Found" title caught by link auditor
        cc = next(v for v in self.venues if v.venue_id == "cafe-charmant")
        bad_dd = audit_venue_link(
            cc,
            check_live=True,
            url_checker=lambda _u: (200, "Page Not Found - DoorDash"),
            html_fetcher=lambda _u: "<a href='https://www.doordash.com/reservations/r/cafecharmant'>Book</a>",
        )
        self.assertFalse(bad_dd.ok)


if __name__ == "__main__":
    unittest.main()
