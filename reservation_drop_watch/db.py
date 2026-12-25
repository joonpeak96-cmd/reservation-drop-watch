"""SQLite persistence for venues, rolling watches, staged drop reminders, and IMAP dedup."""

from __future__ import annotations

import hashlib
import json
import sqlite3
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from .config import NY_TZ, now_et
from .venues import VenueRule, build_booking_deep_link, compute_drop_datetime_et

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS watches (
    watch_id TEXT PRIMARY KEY,
    venue_id TEXT NOT NULL,
    venue_name TEXT NOT NULL,
    platform TEXT NOT NULL,
    dining_date TEXT NOT NULL,
    party_size INTEGER NOT NULL,
    earliest_time TEXT NOT NULL,
    latest_time TEXT NOT NULL,
    drop_at_utc TEXT NOT NULL,
    drop_at_et TEXT NOT NULL,
    booking_url TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS reminders_sent (
    watch_id TEXT NOT NULL,
    stage_minutes INTEGER NOT NULL,
    channels TEXT NOT NULL,
    sent_at TEXT NOT NULL,
    PRIMARY KEY (watch_id, stage_minutes)
);

CREATE TABLE IF NOT EXISTS imap_processed (
    message_id TEXT PRIMARY KEY,
    platform TEXT NOT NULL,
    venue_id TEXT NOT NULL DEFAULT '',
    subject TEXT NOT NULL,
    sender TEXT NOT NULL,
    relayed INTEGER NOT NULL DEFAULT 0,
    processed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_watches_dining_date ON watches(dining_date);
CREATE INDEX IF NOT EXISTS idx_watches_drop_at_utc ON watches(drop_at_utc);
"""


@dataclass(frozen=True)
class WatchRecord:
    watch_id: str
    venue_id: str
    venue_name: str
    platform: str
    dining_date: str
    party_size: int
    earliest_time: str
    latest_time: str
    drop_at_utc: datetime
    drop_at_et: str
    booking_url: str


@dataclass(frozen=True)
class DueReminder:
    watch: WatchRecord
    stage_minutes: int
    seconds_until_drop: int


class ReservationStore:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path))
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.init_schema()

    def close(self) -> None:
        try:
            self.conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        except sqlite3.Error:
            pass
        self.conn.close()

    def __enter__(self) -> "ReservationStore":
        return self

    def __exit__(self, *_: object) -> None:
        self.close()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        self.conn.commit()

    def sync_rolling_watches(
        self,
        venues: list[VenueRule],
        days: int = 31,
        party_size: int = 2,
        earliest_time: str = "18:00",
        latest_time: str = "21:00",
        now_utc: datetime | None = None,
        force: bool = False,
    ) -> dict[str, int | bool]:
        """Upsert watches for [today_et .. today_et + days] across all venues and prune past dates.

        Skips redundant SQLite writes when today_et, window params, and venue config are unchanged.
        """
        current_et = now_et(now_utc)
        today_et: date = current_et.date()
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()

        venue_sig_payload = [
            (
                v.venue_id,
                v.name,
                v.platform,
                v.slug,
                v.rule_type,
                v.release_hour,
                v.release_minute,
                v.days_in_advance,
                v.release_day_of_month,
                v.months_ahead,
                v.booking_url,
            )
            for v in venues
        ]
        sync_sig = hashlib.sha256(
            json.dumps(
                [today_et.isoformat(), days, party_size, earliest_time, latest_time, venue_sig_payload],
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        existing_total = int(self.conn.execute("SELECT COUNT(*) FROM watches").fetchone()[0])
        if not force and existing_total > 0 and self.get_meta("rolling_sync_sig") == sync_sig:
            return {
                "upserted": 0,
                "pruned": 0,
                "total_active": existing_total,
                "skipped_unchanged": True,
            }

        upserted = 0
        active_venue_ids = [v.venue_id for v in venues]
        with self.conn:
            pruned_cur = self.conn.execute(
                "DELETE FROM watches WHERE dining_date < ?",
                (today_et.isoformat(),),
            )
            pruned = pruned_cur.rowcount or 0
            if active_venue_ids:
                placeholders = ",".join("?" for _ in active_venue_ids)
                removed_cur = self.conn.execute(
                    f"DELETE FROM watches WHERE venue_id NOT IN ({placeholders})",
                    active_venue_ids,
                )
                pruned += removed_cur.rowcount or 0
            # Prune orphaned reminder rows for deleted watches
            self.conn.execute(
                "DELETE FROM reminders_sent WHERE watch_id NOT IN (SELECT watch_id FROM watches)"
            )

            for offset in range(0, days + 1):
                target_date = today_et + timedelta(days=offset)
                date_iso = target_date.isoformat()
                for venue in venues:
                    drop_et = compute_drop_datetime_et(venue, target_date)
                    drop_utc = drop_et.astimezone(timezone.utc)
                    watch_id = f"{venue.venue_id}:{date_iso}:p{party_size}"
                    booking_url = build_booking_deep_link(
                        venue=venue,
                        dining_date=target_date,
                        party_size=party_size,
                        earliest_time=earliest_time,
                    )
                    self.conn.execute(
                        """
                        INSERT INTO watches (
                            watch_id, venue_id, venue_name, platform, dining_date,
                            party_size, earliest_time, latest_time,
                            drop_at_utc, drop_at_et, booking_url, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(watch_id) DO UPDATE SET
                            venue_name = excluded.venue_name,
                            platform = excluded.platform,
                            earliest_time = excluded.earliest_time,
                            latest_time = excluded.latest_time,
                            drop_at_utc = excluded.drop_at_utc,
                            drop_at_et = excluded.drop_at_et,
                            booking_url = excluded.booking_url,
                            updated_at = excluded.updated_at
                        """,
                        (
                            watch_id,
                            venue.venue_id,
                            venue.name,
                            venue.platform,
                            date_iso,
                            party_size,
                            earliest_time,
                            latest_time,
                            drop_utc.isoformat(),
                            drop_et.strftime("%Y-%m-%d %I:%M %p %Z"),
                            booking_url,
                            now_iso,
                        ),
                    )
                    upserted += 1

            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES ('rolling_sync_sig', ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (sync_sig,),
            )

        total_active = int(self.conn.execute("SELECT COUNT(*) FROM watches").fetchone()[0])
        return {
            "upserted": upserted,
            "pruned": pruned,
            "total_active": total_active,
            "skipped_unchanged": False,
        }

    def list_drops_for_et_date(self, target_et_date: date) -> list[WatchRecord]:
        """Return all watched drops scheduled to open on a specific America/New_York calendar date."""
        prefix = target_et_date.isoformat()
        rows = self.conn.execute(
            "SELECT * FROM watches WHERE drop_at_et LIKE ? ORDER BY drop_at_utc ASC, venue_name ASC",
            (f"{prefix}%",),
        ).fetchall()
        return [self._row_to_watch(row) for row in rows]

    def prune_old_records(self, retention_days: int = 30, now_utc: datetime | None = None) -> dict[str, int]:
        """Keep cached SQLite DB compact by pruning stale processed IMAP rows."""
        cutoff = ((now_utc or datetime.now(timezone.utc)) - timedelta(days=retention_days)).isoformat()
        with self.conn:
            imap_del = self.conn.execute(
                "DELETE FROM imap_processed WHERE processed_at < ?", (cutoff,)
            ).rowcount or 0
        return {"imap_pruned": imap_del}

    def list_watches(self, venue_id: str = "") -> list[WatchRecord]:
        if venue_id:
            rows = self.conn.execute(
                "SELECT * FROM watches WHERE venue_id = ? ORDER BY dining_date, venue_name",
                (venue_id,),
            ).fetchall()
        else:
            rows = self.conn.execute(
                "SELECT * FROM watches ORDER BY drop_at_utc, venue_name"
            ).fetchall()
        return [self._row_to_watch(row) for row in rows]

    @staticmethod
    def _row_to_watch(row: sqlite3.Row) -> WatchRecord:
        drop_utc = datetime.fromisoformat(row["drop_at_utc"])
        if drop_utc.tzinfo is None:
            drop_utc = drop_utc.replace(tzinfo=timezone.utc)
        return WatchRecord(
            watch_id=row["watch_id"],
            venue_id=row["venue_id"],
            venue_name=row["venue_name"],
            platform=row["platform"],
            dining_date=row["dining_date"],
            party_size=int(row["party_size"]),
            earliest_time=row["earliest_time"],
            latest_time=row["latest_time"],
            drop_at_utc=drop_utc,
            drop_at_et=row["drop_at_et"],
            booking_url=row["booking_url"],
        )

    def _is_reminder_sent(self, watch_id: str, stage_minutes: int) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM reminders_sent WHERE watch_id = ? AND stage_minutes = ?",
            (watch_id, stage_minutes),
        ).fetchone()
        return row is not None

    def mark_reminder_sent(
        self,
        watch_id: str,
        stage_minutes: int,
        channels: Iterable[str],
        now_utc: datetime | None = None,
    ) -> None:
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        channels_str = ",".join(sorted(set(channels)))
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO reminders_sent (watch_id, stage_minutes, channels, sent_at)
                VALUES (?, ?, ?, ?)
                """,
                (watch_id, stage_minutes, channels_str, now_iso),
            )

    def find_due_reminders(
        self,
        reminder_minutes: tuple[int, ...],
        grace_seconds: int = 600,
        now_utc: datetime | None = None,
        top_priority_venue_ids: set[str] | None = None,
        top_priority_extra_minutes: tuple[int, ...] = (5,),
    ) -> list[DueReminder]:
        """Find staged reminders whose trigger window [target_time, target_time + grace] contains now.

        Uses the drop_at_utc SQLite index to scan only upcoming watches within max stage horizon.
        """
        now = now_utc or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)

        all_stages = set(reminder_minutes) | set(top_priority_extra_minutes)
        if not all_stages:
            return []
        max_horizon = timedelta(minutes=max(all_stages) + 5)
        upper_bound_iso = (now + max_horizon).isoformat()

        rows = self.conn.execute(
            "SELECT * FROM watches WHERE drop_at_utc > ? AND drop_at_utc <= ? ORDER BY drop_at_utc ASC",
            (now.isoformat(), upper_bound_iso),
        ).fetchall()
        if not rows:
            return []

        watches = [self._row_to_watch(row) for row in rows]
        watch_ids = [w.watch_id for w in watches]
        placeholders = ",".join("?" for _ in watch_ids)
        sent_pairs = {
            (r["watch_id"], int(r["stage_minutes"]))
            for r in self.conn.execute(
                f"SELECT watch_id, stage_minutes FROM reminders_sent WHERE watch_id IN ({placeholders})",
                watch_ids,
            ).fetchall()
        }

        top_ids = top_priority_venue_ids or set()
        due: list[DueReminder] = []
        for watch in watches:
            if now >= watch.drop_at_utc:
                continue
            seconds_until_drop = int((watch.drop_at_utc - now).total_seconds())
            stages = (
                tuple(sorted(set(reminder_minutes) | set(top_priority_extra_minutes), reverse=True))
                if watch.venue_id in top_ids
                else reminder_minutes
            )
            for stage in stages:
                trigger_at = watch.drop_at_utc - timedelta(minutes=stage)
                effective_grace = max(grace_seconds, 4200) if stage >= 60 else grace_seconds
                window_end = trigger_at + timedelta(seconds=effective_grace)
                if trigger_at <= now <= window_end:
                    if (watch.watch_id, stage) not in sent_pairs:
                        due.append(
                            DueReminder(
                                watch=watch,
                                stage_minutes=stage,
                                seconds_until_drop=seconds_until_drop,
                            )
                        )
        # Always deliver TOP PRIORITY venues (e.g. 4 Charles Prime Rib) first!
        due.sort(
            key=lambda r: (
                0 if r.watch.venue_id in top_ids else 1,
                r.watch.drop_at_utc,
                r.stage_minutes,
                r.watch.venue_name,
            )
        )
        return due

    def list_upcoming_drops(self, limit: int = 20, now_utc: datetime | None = None) -> list[WatchRecord]:
        now = now_utc or datetime.now(timezone.utc)
        rows = self.conn.execute(
            "SELECT * FROM watches WHERE drop_at_utc >= ? ORDER BY drop_at_utc ASC LIMIT ?",
            (now.isoformat(), limit),
        ).fetchall()
        return [self._row_to_watch(row) for row in rows]

    def has_active_watch(self, venue_id: str, dining_date: str = "") -> WatchRecord | None:
        if dining_date:
            row = self.conn.execute(
                "SELECT * FROM watches WHERE venue_id = ? AND dining_date = ? LIMIT 1",
                (venue_id, dining_date),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT * FROM watches WHERE venue_id = ? ORDER BY dining_date ASC LIMIT 1",
                (venue_id,),
            ).fetchone()
        return self._row_to_watch(row) if row else None

    def is_imap_processed(self, message_id: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM imap_processed WHERE message_id = ?",
            (message_id,),
        ).fetchone()
        return row is not None

    def mark_imap_processed(
        self,
        message_id: str,
        platform: str,
        subject: str,
        sender: str,
        venue_id: str = "",
        relayed: bool = False,
        now_utc: datetime | None = None,
    ) -> None:
        now_iso = (now_utc or datetime.now(timezone.utc)).isoformat()
        with self.conn:
            self.conn.execute(
                """
                INSERT OR IGNORE INTO imap_processed (
                    message_id, platform, venue_id, subject, sender, relayed, processed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (message_id, platform, venue_id, subject, sender, 1 if relayed else 0, now_iso),
            )

    def format_drop_et(self, dt_utc: datetime) -> str:
        return dt_utc.astimezone(NY_TZ).strftime("%Y-%m-%d %I:%M %p %Z")

    def get_meta(self, key: str) -> str:
        row = self.conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return str(row["value"]) if row else ""

    def set_meta(self, key: str, value: str) -> None:
        with self.conn:
            self.conn.execute(
                "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (key, value),
            )
