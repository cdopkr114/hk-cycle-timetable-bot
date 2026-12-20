# Privacy Policy / 隱私權保護政策

*Last updated: 2026-12-13*

HK Cycle Timetable Bot ("the Bot") is an open-source, non-commercial educational utility designed for Hong Kong primary and secondary school students. We follow a strict **data minimization** principle.

---

## 1. Data We Store / 我們儲存的資料

When you actively configure the Bot via `/setup`, `/timetable`, or `/calibrate`, the Bot stores only the minimum information required to render your timetable:

- Your numeric **Discord User ID** (used solely to isolate your personal timetable from other users).
- Your selected **school calendar binding** (public school calendar URL / offline cycle settings / calibration anchor).
- Your **timetable configuration** (period times, subject codes, rooms, teachers if entered, optional day reminders, UI language preference, and optional nightly DM push preference).
- Optional **classmate share codes** (`HK-XXXXXX`, auto-expiring after 180 days), **B2C2B managed class sync groups** (`CLS-XXXXXX`), or **community school calendar snapshots** (`CAL-XXXXXX`) that you explicitly choose to publish.
  - Managed class consoles display **only anonymous aggregate counts** (active synced member count, avoided duplicate setups, sync pushes, and query counts). Class managers can **never** view student IDs, names, individual elective choices, personal reminders, or personal calibration overrides.
  - Leaving a managed class, disbanding a managed class, or deleting the manager's account immediately detaches synced students while keeping every student's personal timetable completely intact.

## 2. Data We NEVER Collect / 我們絕不收集的資料

- We **never** request or enable Discord's Message Content Intent (`message_content`), and we **never** read, log, or store any server or DM chat messages.
- We **never** collect real names, student IDs, phone numbers, email addresses, passwords, or school intranet (`eClass` / `WebSAMS`) credentials.
- We **never** send your timetable or uploaded files to any third-party paid AI API or analytics service. PDF files uploaded in `/setup` are parsed locally in memory and immediately discarded.

## 3. Data Retention & Instant Deletion / 資料保存與一鍵徹底刪除

- You can export your personal timetable JSON at any time via `/setup` → **More → Export**.
- You can permanently delete all your personal data at any time via `/setup` → **More → Delete** (with two-step confirmation). Deletion immediately removes your profile, calibrations, and created share codes from SQLite.
- If you created a community school calendar snapshot (`CAL-XXXXXX`) that other students actively rely on, your creator ID is immediately anonymized (`""`) while preserving the shared public calendar for those students.

## 4. Self-Hosting & Contact / 自部署說明與聯絡方式

Because HK Cycle Timetable Bot is MIT-licensed open-source software, individual instances may be hosted by independent operators. If you use a community-hosted instance, please contact the operator of that instance for host-specific inquiries, or open an issue on the project's GitHub repository for software security/privacy questions.
