# Changelog

All notable changes to **HK Cycle Timetable Bot** are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [1.0.0] - 2026-12-14

### Added
- **Multi-Mode HK Calendar Engine**:
  - Live public `.ics` auto-discovery with DNS-pinned SSRF protection (`ssrf_guard.py`) and 12-second discovery budget.
  - Offline Cycle Day (`Day 1–N`), Odd/Even Week (`Week A/B`), and Hong Kong Primary School Fixed Mon–Fri Weekly modes with built-in 2025–2028 HK statutory public holidays.
  - Typhoon / rainstorm one-tap manual calibration (`/calibrate`) and compressed timetable day support.
  - Immutable community school calendar snapshots (`CAL-XXXXXX`) with weekday cross-validation against AI hallucinations.
  - Optional polite HK school `.ics` / web calendar scanner (`scan_hk_schools.py`) using EDB public open data (`SCH_LOC_EDB.json`), supporting full cycle `.ics`, events-only `.ics`, and official dynamic web calendars.
- **Dual-Track Zero-AI-Cost Timetable Import**:
  - Local `pdfplumber` PDF/JSON modal upload supporting Chinese, Arabic, Roman, letter, Mon–Fri, transposed, and borderless timetable layouts.
  - Copyable prompt → compact JSON workflow compatible with any free external AI tool.
  - Visual single-lesson editor, custom regular/compressed bell schedule editor, elective groups with room overrides, and JSON backup/restore.
- **Trilingual UX & Native Discord Localization**:
  - Full Traditional Chinese (`zh-Hant`), Simplified Chinese (`zh-Hans`), and English (`en`) UI, 120+ HK primary/secondary subject codes & smart packing reminders, plus Discord native `app_commands.Translator`.
- **Sharing, Nightly DM Push & User Install**:
  - 10-second classmate share codes (`HK-XXXXXX`), `/share` one-tap User Install & Server Invite panel, persistent paginated `/timetable` cards with live lesson countdown, and weekend-quiet nightly HKT DM push.
- **Operations & Open-Source Governance**:
  - Single-process SQLite (WAL) two-tier isolation, daily online backup & weekly rescan `systemd` timers, `Dockerfile` / `docker-compose.yml`, GitHub Actions CI, `PRIVACY.md`, `TERMS.md`, `SECURITY.md`, `CONTRIBUTING.md`, and `CODE_OF_CONDUCT.md`.
