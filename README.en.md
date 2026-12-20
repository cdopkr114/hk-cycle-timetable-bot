<div align="center">

# 📅 HK Cycle Timetable Bot

### Zero-PC, Trilingual Discord Timetable Bot for Hong Kong Primary & Secondary Schools

*Supports Hong Kong Cycle Days (`Day 1–N`), Fixed Mon–Fri Weekly (Primary), Odd/Even Weeks (`Week A/B`), compressed timetables, typhoon/rainstorm calibration, elective splits, nightly DM push, and Discord User Install.*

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
- **Classmate 10-Second Share Codes (`HK-XXXXXX`) & `/share`**: One student sets up the class timetable; classmates paste a code, pick their electives, and finish in 10 seconds.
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
