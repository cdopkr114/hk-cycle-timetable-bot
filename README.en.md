# 📅 HK Cycle Timetable Bot

**Do I need my PE kit tomorrow?** Run `/timetable` in Discord to check the cycle day, lesson times, rooms and what to pack for your next school day.

[**➕ Add to My Discord**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) · [Add to Server](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands) · [繁體中文](README.md) · [Self-hosting](#self-hosting)

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python 3.11 / 3.12](https://img.shields.io/badge/Python-3.11%20%7C%203.12-3776AB?logo=python&logoColor=white)](.github/workflows/ci.yml)
[![MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

HKTT is built for Hong Kong primary and secondary schools. Class reps can update one timetable for everyone while students choose their own electives and reminders. Use `/setup` to switch between English, Traditional Chinese and Simplified Chinese.

[Use an invitation](#use-an-invitation) · [Publish a class timetable](#publish-a-class-timetable) · [Import your timetable](#calendars-and-files) · [Privacy and deletion](#privacy-and-deletion)

## Try it in Discord

Choose **Add to My Discord** to use HKTT without adding it to a server. Both links above install the public bot run by the project maintainer, who hosts your data. See the [privacy policy](PRIVACY.md) and [terms of service](TERMS.md).

1. DM the bot `/timetable`. New users can choose **Try Sample Timetable** without uploading a file.
2. On the timetable card, choose **Lookup** and enter `Day 3`. Here's the start of the morning for [fictional Class 4A](examples/timetable.example.json).

> **📚 Class 4A · Day 3 · Morning excerpt**<br>
> `P1 08:30–09:15` 🔤 English · R301<br>
> `P2 09:30–10:15` 👕 PE · GYM<br>
> `P3 10:20–11:05` 👕 PE · GYM
>
> 💡 Remember your PE kit, sports shoes and water bottle!

Try `Day 1` next. The card shows that first-period Chemistry has moved to **R302**.

Wondering if tomorrow is a holiday? Choose **Tomorrow** under `option` in `/timetable`. Leave it blank to skip holidays and find the next school day. You can also view the next seven days together.

## Use an invitation

Use **six-character codes** on the issuing bot. For an **HKTT NETWORK** invitation, open `/setup` → **Network** → **Enter Invite** on a bot connected to the issuer. Paste the full invitation including `@domain`. Check the source, school and class before confirming.

| Code | How to use it |
| --- | --- |
| `CLS-…` | **Follow class updates.** Open `/class` → **Join Class**. Paste the code or full class invitation and check the class before joining. |
| `HK-…` | **Copy a timetable.** Open `/setup` → **Enter Code**. If the button is missing, open **More** first. Later changes won't sync. |
| `CAL-…` | **Reuse a calendar.** Open `/setup` → **Calendar** → **Cal Lib** → **Search**. Check the academic year before adopting the snapshot. Import lessons and rooms separately. |

### Publish a class timetable

1. As class rep, [set up the calendar and timetable](#calendars-and-files), then choose `/class` → **Publish Class**.
2. Check the preview and confirm. Choose **Invite**, copy the invitation and send it to your classmates.
3. After editing the timetable, return to `/class` and choose **Push Update**. Students keep their electives and reminders. If they leave, they keep their current timetable.

For classmates on different bots, choose **Network** in `/setup` or `/class`. Check the attached preview before publishing and send the invitation privately. Network timetable and calendar copies expire after seven days. Classes sync periodically. Operators can [configure a hub, direct peers or both](docs/network.md#operator-quick-start). This feature defaults to off.

For a one-off copy, use `/setup` → **More** → **New Code**. To share just the bot's installation links, use `/share`.

## Calendars and files

**The calendar tells you when Day 3 falls. The timetable tells you what you have on Day 3.** Set up both in `/setup`.

Tried the sample? Start with **Manage Cal** → **Switch**. Once you have a timetable, the **Timetable** button changes to **Update TT**.

1. **Choose a calendar.** Open **Calendar** → **Live .ics** for a public school calendar. If you can't find the cycle days, choose **Cycle Day** and enter the cycle length and a known school day, for example `6` and `2026-09-01 Day 1`. **Weekly** covers fixed Monday–Friday schedules. **Odd/Even** covers alternating weeks A and B.
2. **Add your lessons.** Choose **Timetable** → **PDF/JSON**. PDFs must contain selectable text and fit within **2 MiB and 3 pages**. For scans or complex tables, convert the timetable to JSON first. JSON uploads can be up to **512 KiB**.
3. **Check a day with a double period.** Confirm your electives if prompted. Fix individual rooms in **Update TT** → **Edit Day**. If afternoon times look wrong, check regular and compressed schedules under **Bells**.

For grade-specific closures, enter a class such as `4A` or `S.4B`. If HKTT can't identify the grade, it uses school-wide dates.

### Nightly reminders and school closures

- **Get tomorrow's timetable.** After importing, open **Nightly DM** in `/setup`. If you have elective groups, open **Personal** first. Choose a half-hour slot from 20:00 to 22:30 HKT and try **Send Test DM**. Scheduled reminders go out only on the evening before a regular school day.
- **After a typhoon or black rainstorm**, use `/calibrate` to set the cycle day or Week A/B for the return date. Fixed weekly schedules let you mark closures without shifting weekdays. Class reps can use `/class` → **Class Calibrate**. Check school notices for exam and reopening arrangements.

### Privacy and deletion

- Remove names, student numbers and contact details before uploading. Use only public calendar URLs. The bot parses PDFs on its host without an AI key. An external conversion service receives any material you send it.
- In a channel, only you see your timetable by default. Choose **Preview post** and confirm to publish just the date or cycle day, period numbers and times. Share codes can include teachers and rooms, so send them only to the intended classmates.
- `/setup` → **More** offers **Export** and **Delete**. Deleting your profile removes it from the live database. Older backups remain until rotation, and messages and other people's copies can persist. See [data retention](PRIVACY.md).

## Self-hosting

Use **Python 3.11–3.12** or **Docker Compose**. Run one bot process per database.

### Prepare your Discord application

1. Create an app in the [Discord Developer Portal](https://discord.com/developers/applications) and get its token from the **Bot** page. Leave privileged intents off and Administrator unchecked.
2. Follow [Discord's installation guide](https://docs.discord.com/developers/quick-start/getting-started). Under **Installation**, select `applications.commands` for User Install and both `bot` and `applications.commands` for Guild Install. Save your app's install link for testing.
3. HKTT [receives interactions over the Gateway](https://docs.discord.com/developers/interactions/receiving-and-responding). Leave **Interactions Endpoint URL** blank.

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot
umask 077
[ -e .env ] || cp .env.example .env
chmod 600 .env
```

Open `.env` in an editor and set `DISCORD_BOT_TOKEN`. Leave `DEV_GUILD_ID` blank for global commands. Keep `.env` out of version control.

### Python

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python src/bot.py
```

For a Linux systemd user service, install the dependencies, stop any foreground process for this bot, then run `./bot_ctl.sh check` and `./bot_ctl.sh start`.

### Docker Compose

```bash
docker compose up -d --build
docker compose logs --tail 30 hk-timetable-bot
```

The default SQLite database is `data/timetable.db`. Compose mounts the `timetable_data` volume at `/app/data`. Use `docker compose down` to stop the service and keep the volume.

### Verify your installation

Once you see `HK Cycle Timetable Bot online`, install the bot using **your own app's install link** and DM it `/setup` and `/timetable`. The links at the top of this page install the public bot.

<details>
<summary>Operator settings, backups and the school directory</summary>

- **Policy links.** By default, `/setup` links to the project's [privacy policy](PRIVACY.md) and [terms of service](TERMS.md). Before inviting others, publish your own policies and set `PRIVACY_POLICY_URL` and `TERMS_OF_SERVICE_URL` to their public HTTPS addresses. Enter the same URLs separately in the Discord Developer Portal.
- **Backups.** The bot periodically backs up SQLite and keeps the **7 newest copies** by default. To back up manually, run `./bot_ctl.sh backup` or `docker compose exec hk-timetable-bot python src/db.py backup`. Protect the database, backups, exports and logs.
- **Optional school directory.** New instances start with an empty directory. `./bot_ctl.sh refresh-directory` reads the Hong Kong Education Bureau's `SCH_LOC_EDB.json` via `data.gov.hk` and contacts public school websites. On systemd, `./bot_ctl.sh install-timers` enables both daily backups and weekly directory updates.
- HKTT is independent of the Education Bureau and individual schools. Webmasters can [request a calendar fix or opt out](https://github.com/cdopkr114/hk-cycle-timetable-bot/issues/new?template=school_calendar_request.yml). Operators can set `OPT_OUT_HOSTS` in `.env`.

</details>

## Development

Create the virtual environment and install dependencies as shown under [Python](#python), then run the tests from the project root. You can leave the bot offline and the Discord token unset.

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

[Contributing](CONTRIBUTING.md) · [Architecture (Traditional Chinese)](docs/refactoring.md) · [Changelog](CHANGELOG.md) · [Report a security issue privately](SECURITY.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [MIT License](LICENSE)
