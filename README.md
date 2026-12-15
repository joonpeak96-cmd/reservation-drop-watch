# reservation-drop-watch

Zero-dependency **Python 3.12** human-in-the-loop watcher for **14 hard-to-get NYC restaurants** across **Resy**, **Tock**, and **OpenTable**.

> **Strictly Human-in-the-Loop:** Staged drop countdowns, pre-filled 1-tap booking deep links, and read-only Gmail IMAP Notify cancellation relays only — **no auto-booking, no botting, and no CAPTCHA bypass**.

## Pre-Seeded NYC Venues (`config/nyc_top_venues.json`)

| Platform | Venues & `America/New_York` Release Rules |
| --- | --- |
| **Resy (11)** | **🚨 4 Charles Prime Rib [TOP PRIORITY]** (21d 9am ET), **The Four Horsemen** (30d 7am ET), **Torrisi** (30d 10am ET), **Via Carota** (30d 10am ET), **Straker's NYC** (14d 12am ET), **Ambassadors Clubhouse** (1st & 15th 12am ET), **I Sodi** (14d 12am ET), **L'Artusi** (14d 9am ET), **Lilia** (30d 10am ET), **Bungalow** (20d 11am ET), **Keens Steakhouse** (30d 12am ET) |
| **DoorDash Reservations (4)** | **Cafe Charmant** (7d 9am ET), **Or'esh** (7d 10am ET), **The Eighty Six** (14d 9am ET), **The Corner Store** (14d 10am ET) |
| **OpenTable (3)** | **Don Angie** (7d 9am ET), **Una Pizza Napoletana** (14d 9am ET), **San Sabino** (30d 9am ET) |
| **SevenRooms (1)** | **Semma** (15d 9am ET) |
| **Tock (1)** | **Atomix** (1st of month 3pm ET) |

## Features

- **31-Day Rolling Watch Sync (6:00 PM – 9:00 PM + 2/4/6-Person Autofill Links):** `sync-rolling-watches --days 31 --party 2 --earliest 18:00 --latest 21:00` watches every date in the next month across all 14 venues, filters Notify emails to the `18:00–21:00` window, and includes 1-tap pre-filled deep links for **Party of 2, 4, and 6** (`RES_PARTY_SIZES=2,4,6`) in every Discord & Gmail alert.
- **Staged Drop Reminders (`tick`):** Configurable `RES_REMINDER_MINUTES=20,10` and `RES_REMINDER_GRACE_SECONDS=600` to absorb GitHub Actions cron jitter without missing or double-firing alerts.
- **Read-Only Gmail IMAP Notify Relay (`poll-imap`):** Opens Gmail `INBOX` in `readonly=True` mode and relays official Resy, OpenTable, and Tock Notify/waitlist emails with 1-tap deep links.
- **Discord + Gmail SMTP Alerts:** Uses `RES_DISCORD_WEBHOOK_URL` and reuses `IMAP_PASSWORD` for Gmail SMTP.
- **24/7 GitHub Actions + Monthly Keep-Alive:**
  - `.github/workflows/watch.yml` runs every 5 minutes (`*/5 * * * *`) plus manual `workflow_dispatch` with a `send_test_alert` toggle and `actions/cache@v4` for `data/reservations.db`.
  - `.github/workflows/keepalive.yml` runs monthly (`0 12 1 * *`) updating `.github/last_keepalive.txt` via `GITHUB_TOKEN` so GitHub never auto-pauses scheduled workflows after 60 days.

## Quick Start

```bash
python -m reservation_drop_watch list-venues
python -m reservation_drop_watch sync-rolling-watches --days 31 --party 2 --earliest 18:00 --latest 21:00
python -m reservation_drop_watch upcoming-drops
python -m unittest discover -s tests -v
```

## GitHub Actions Secrets

Configure these repository secrets under **Settings → Secrets and variables → Actions**:

- `RES_DISCORD_WEBHOOK_URL`
- `EMAIL_ADDRESS`
- `IMAP_PASSWORD` (Gmail App Password, reused for read-only IMAP + Gmail SMTP)
