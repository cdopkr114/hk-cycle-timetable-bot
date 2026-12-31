# 📅 HK Cycle Timetable Bot

A Discord timetable for Hong Kong primary and secondary schools. Run `/timetable` to see the next school day, lesson times and rooms. A class representative can publish updates while students keep their own electives, reminders and calendar adjustments.

[![CI](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml/badge.svg)](https://github.com/cdopkr114/hk-cycle-timetable-bot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![discord.py](https://img.shields.io/badge/discord.py-2.7%2B-5865F2?logo=discord&logoColor=white)](https://github.com/Rapptz/discord.py)
[![SQLite](https://img.shields.io/badge/Storage-SQLite-003B57?logo=sqlite&logoColor=white)](https://www.sqlite.org/)
[![License: MIT](https://img.shields.io/badge/License-MIT-22C55E.svg)](LICENSE)

[**➕ Add to Discord (User Install)**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) · [Add to Server](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands) · [繁體中文](README.md) · [Self-hosting](#self-hosting) · [Privacy and deletion](PRIVACY.md) · [Security](SECURITY.md) · [Contributing](CONTRIBUTING.md)

## Try it in Discord

- **Hosted public instance (no setup required):** [**User Install (DMs & anywhere in Discord, recommended)**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=1&scope=applications.commands) | [**Add to a Discord Server**](https://discord.com/oauth2/authorize?client_id=1579055736342716499&integration_type=0&scope=bot%20applications.commands)
- These links connect to the public instance operated by the project maintainer (data is stored on that host; see [Privacy and deletion](PRIVACY.md)). To keep data on your own host, follow [Self-hosting](#self-hosting) below. Every instance has its own database; redeem invitations on the bot that issued them.

1. **Try the demo.** From a new account, DM the bot `/setup`, choose **Timetable → Try Demo**, then run `/timetable`. The demo uses a [fictional Class 4A timetable](examples/timetable.example.json).
2. **Load your timetable.** Paste a classmate's invitation into **Enter Code**. To set up your own, select the calendar first and upload a PDF or JSON timetable. Check double periods, electives and afternoon times after import.
3. **Check a day.** The default view shows the next school day. You can also choose today, tomorrow, the next seven days, a date or a slot like `Day 5`. Review the private preview before confirming a public post.

| Task | Where to start |
| --- | --- |
| Copy a classmate's timetable | Redeem an `HK-…` code in `/setup`. Later changes to the original stay separate. |
| Follow class updates | Set up the calendar and lessons, then publish with `/class`. Students join with `CLS-…` and keep their timetables when they leave. |
| Reuse a school calendar | Search the calendar library or adopt a `CAL-…` snapshot. |
| Correct a cycle after a suspension | Use `/calibrate` to set the actual Day or Week A/B from a school notice. |
| Get a reminder | Opt in through `/setup` and select a time from 20:00 to 22:30 HKT. The bot sends reminders for days with lessons. |
| Invite someone to the bot | Use `/share` for install links. |

## Calendars and files

- Choose a fixed Monday–Friday schedule, an offline cycle, alternating weeks, public school `.ics` feeds or calendar snapshots. New instances start without a populated school directory. For grade-specific closures, enter a recognizable class such as `4A` or `S.4B`. Unknown grades use the school-wide calendar.
- The interface supports Traditional Chinese, Simplified Chinese and English. Configure regular and compressed bells, room overrides and daily reminders. Check official notices for examinations and weather closures.
- Text-based PDFs are parsed on the host, up to **2 MiB and 3 pages**. Use JSON for scans or complex layouts. Remove names, student numbers and contact details before using any external conversion tool. The bot needs no AI credentials.

## Self-hosting

Use Python 3.11 or 3.12, or Docker Compose. Create an application and get its bot token using [Discord's setup guide](https://docs.discord.com/developers/quick-start/getting-started). Under Installation, select `applications.commands` for User Install and both `bot` and `applications.commands` for Guild Install. Leave privileged intents off, omit Administrator and leave the Interactions Endpoint URL blank for Gateway delivery.

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot
umask 077
[ -e .env ] || cp .env.example .env
chmod 600 .env
```

Set `DISCORD_BOT_TOKEN` in `.env` with an editor. Leave `DEV_GUILD_ID` empty for global commands.

`/setup` links to the project's [privacy policy](PRIVACY.md) and [terms of service](TERMS.md) by default. For your own instance, publish documents that describe your practices. Set `PRIVACY_POLICY_URL` and `TERMS_OF_SERVICE_URL` to their public HTTPS addresses. Enter the same links separately in the [Discord Developer Portal](https://discord.com/developers/applications). Changes to `.env` affect only the in-app links.

Choose one method below and run one bot process per database.

### Python

```bash
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python src/bot.py
```

After `HK Cycle Timetable Bot online` appears, install the app from its Discord link and DM it `/setup`. For a Linux systemd user service, stop the foreground process and use `./bot_ctl.sh check` followed by `./bot_ctl.sh start`.

### Docker Compose

```bash
docker compose up -d --build
docker compose logs --tail 30 hk-timetable-bot
```

The default database is `data/timetable.db`. Compose mounts the `timetable_data` volume at `/app/data`. Use `docker compose down` to stop the service while keeping the volume.

### Backups, directory and privacy

- The bot periodically backs up SQLite and normally keeps the **7 newest copies**. For a manual backup run `./bot_ctl.sh backup` or `docker compose exec hk-timetable-bot python src/db.py backup`. Protect the database, backups, logs and exports.
- **Optional directory.** `./bot_ctl.sh refresh-directory` contacts EDB and public school websites. On systemd, `./bot_ctl.sh install-timers` enables both daily backups and weekly directory updates. Skip it for personal or offline use.
- **More** in `/setup` offers timetable export and profile deletion. Deletion removes the active profile. Earlier backups remain until rotation and others may keep shared copies. See [Privacy and retention](PRIVACY.md).
- The optional scanner reads `SCH_LOC_EDB.json` from the Education Bureau of the Hong Kong SAR Government via `data.gov.hk`. This project is independent of the bureau and individual schools. Webmasters can use the School Calendar / Opt-Out form. Operators can set `OPT_OUT_HOSTS` in `.env`.

## Development

After installing dependencies, run the tests from the project root without a Discord token.

```bash
.venv/bin/python -m unittest discover -s tests -t . -v
```

[Architecture (Chinese)](docs/refactoring.md) · [Contributing](CONTRIBUTING.md) · [Changelog](CHANGELOG.md) · [Terms](TERMS.md) · [Code of Conduct](CODE_OF_CONDUCT.md) · [MIT License](LICENSE)
