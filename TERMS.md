# Terms of Service / 使用條款與公益免責說明

*Last updated: 2026-12-14*

By installing or using **HK Cycle Timetable Bot** ("the Bot") in a Discord server or via Discord User Install, you agree to the following simple terms:

## 1. Educational & Personal Use Only / 僅供個人學業與公益用途

- The Bot is a free, open-source, community-oriented timetable helper for Hong Kong primary and secondary school students.
- The Bot is **not** affiliated with, endorsed by, or officially operated by the Hong Kong Education Bureau (EDB) or any individual school.
- Public Hong Kong school directory metadata used by the optional scanner (`scan_hk_schools.py`) is sourced from the **Education Bureau (EDB), Government of the Hong Kong Special Administrative Region** open dataset (`SCH_LOC_EDB.json` via `data.gov.hk`) strictly for non-commercial educational reference.

## 2. Accuracy Disclaimer / 校曆與課表準確性免責

- School calendars, typhoon/rainstorm suspensions, compressed timetables, and exam dates are subject to official school announcements.
- While the Bot provides automatic public `.ics` syncing, offline cycle calculation, and manual `/calibrate` overrides, you remain responsible for verifying critical dates (such as examinations, special assemblies, and severe weather arrangements) against your school's official notices.

## 3. Acceptable Use / 合理使用規範

- Do not attempt to abuse the Bot's URL fetcher to probe private networks, internal hosts, or non-public school intranets (enforced automatically by SSRF protection and rate limits).
- Do not upload malicious, encrypted, or oversized files, or intentionally publish falsified school calendar snapshots (`CAL-XXXXXX`).
- Do not include sensitive personal information (such as student IDs or private contact details) in shared templates or snapshots.

## 4. School Webmaster Opt-Out / 學校網站管理員退出收錄說明

- The Bot only fetches publicly accessible school calendar pages or `.ics` feeds with rate limits, strict timeouts, and a transparent `User-Agent` pointing to this repository.
- If you are a school administrator or webmaster and prefer that your school's public website or `.ics` feed not be probed or listed in community-hosted directories, please open an issue on GitHub (using the School Calendar / Opt-Out template) and it will be promptly removed and excluded.

## 5. Open-Source License / 開源協議

This software is provided **"AS IS"**, without warranty of any kind, under the [**MIT License**](LICENSE).
