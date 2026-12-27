<div align="center">

# 📅 HK Cycle Timetable Bot

### B2C2B, Zero-PC, Trilingual Cycle Timetable Synchronization System for Hong Kong Schools

*Managers configure the school calendar and base class timetable once via `/class`; students join with a `CLS-XXXXXX` code, keep personal electives and reminders, and automatically stay in sync with timetable changes and typhoon calibrations. Discord is the current delivery adapter over a decoupled Python + SQLite core.*

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.7%2B-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![SQLite](https://img.shields.io/badge/Storage-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

[**繁體中文 README**](README.md) · [**Privacy Policy**](PRIVACY.md) · [**Terms of Service**](TERMS.md) · [**Security**](SECURITY.md) · [**Contributing**](CONTRIBUTING.md)

</div>

---

## Why This Project?

Most Hong Kong secondary schools run on a **Cycle Day system** (`Day 1–6`, `Day 1–7`, or `Day 1–8`) rather than a fixed Monday–Friday schedule. Whenever public holidays, typhoons (T8+), black rainstorm warnings, exam weeks, or compressed timetables happen, students have to cross-check calendars manually to figure out what cycle day tomorrow is, which elective room to go to, and whether to pack PE uniform.

**HK Cycle Timetable Bot** solves this with a mobile-first Discord experience requiring **zero PC setup** and **zero paid AI API costs**.

## Key Features

- **Multi-Mode HK Calendar Engine**:
  - **Live Public `.ics` Auto-Discovery**: Hardened SSRF-protected fetcher with 12-second discovery budget, supporting `Day 1–14`, Roman numerals (`I–XIV`), letter days (`A–H`), hybrid events-only `.ics`, and 300+ indexed HK schools directory.
  - **Offline Cycle / Odd-Even / Fixed Weekly**: Built-in 2025–2028 Hong Kong statutory public holidays, editable school holidays/exams/compressed days, and dedicated Primary School fixed Mon–Fri mode.
  - **Immutable School Calendar Snapshots (`CAL-XXXXXX`)**: Community-shared school calendars with weekday cross-validation against AI table hallucinations.
- **Dual-Track Timetable Import (Zero AI Server Cost)**:
  - **Direct PDF / JSON Upload** inside Discord modals via local `pdfplumber` parsing (supports standard, transposed, and borderless tables).
  - **Copyable Prompt → Compact JSON**: Works with any free AI chat tool for screenshots, eClass, aSc, or Excel timetables.
- **Full Trilingual UX**: Traditional Chinese (`zh-Hant`), Simplified Chinese (`zh-Hans`), and English (`en`) across embeds, modals, 120+ HK subject codes/packing reminders, and native Discord slash-command translations.
- **B2C2B Managed Class Sync Console (`/class`)**: One manager sets up the calendar & timetable, publishes a versioned `CLS-XXXXXX` class, broadcasts timetable edits & class-wide typhoon calibrations, views anonymous aggregate deployment metrics (active students, avoided duplicate setups, sync pushes, query counts), rotates join codes, and exports/imports zero-PII `b2c2b_class_pack_v1` bundles. Students automatically sync while preserving personal electives, reminders, languages, and personal calibration overrides.
- **Decoupled Core Architecture**: Pure-Python platform modules (`class_sync_service.py`, `schedule_engine.py`, `db.py`, `timetable_parser.py`, `calendar_parser.py`, `ics_utils.py`, `ssrf_guard.py`) contain zero `discord` imports so web/mobile adapters can be added without rewriting scheduling or sync logic.
- **Classmate invitations** open from `/setup` → **More** → **Share Code**. Long-press the reply and choose **Copy Text** to send the personal install link, instructions and timetable code (`HK-XXXXXX`) together. Classmates can paste the entire invitation or just the code in `/setup` → **Share Code** (or **More** → **Redeem**). Use `/share` for the bot alone and `/class` for live class updates (`CLS-XXXXXX`).
- **Lightweight Single-Process Footprint**: Pure Python + SQLite (WAL mode), using ~40–60 MB RAM.

## Quick Self-Hosting

### Option 1: Local Python / `systemd`

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
# Edit .env and set DISCORD_BOT_TOKEN=...
./bot_ctl.sh start
```

### Option 2: Docker Compose

```bash
cp .env.example .env
# Edit .env and set DISCORD_BOT_TOKEN=...
docker compose up -d --build
```

## Running Tests

```bash
python -m unittest discover -s tests -v
```

## Privacy, Attribution & School Opt-Out

- **Privacy First**: Does not request Discord `message_content` intent; supports instant JSON backup and two-step complete data deletion. See [PRIVACY.md](PRIVACY.md) and [TERMS.md](TERMS.md).
- **Data Attribution**: The optional HK school scanner (`scan_hk_schools.py`) reads public school location metadata (`SCH_LOC_EDB.json`) published by the **Education Bureau (EDB), Government of the Hong Kong Special Administrative Region** via `data.gov.hk` for non-commercial educational use only. This project is not affiliated with EDB or any school.
- **School Webmaster Opt-Out**: Only publicly accessible pages/feeds are fetched with strict rate limits and a transparent repository `User-Agent`. School administrators may open an issue anytime to request immediate exclusion.

## License

Released under the [MIT License](LICENSE).
