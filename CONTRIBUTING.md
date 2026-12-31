# Contributing to HK Cycle Timetable Bot / 參與貢獻指南

Thank you for your interest in contributing to **HK Cycle Timetable Bot**! Whether you are a Hong Kong student adding support for your school's timetable format, fixing a translation, or improving the calendar engine, all contributions are warmly welcomed.

---

## 1. Local Development Setup / 本機開發環境

```bash
git clone https://github.com/cdopkr114/hk-cycle-timetable-bot.git
cd hk-cycle-timetable-bot

python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt -r requirements-dev.txt
python -m pip check
```

Tests use synthetic data and work without a bot token. For a live test, follow the [self-hosting guide](README.en.md#self-hosting) with a separate development application and an optional `DEV_GUILD_ID`. Keep your working database and backups outside any attachments.

## 2. Running Tests / 執行自動化測試

Before opening a Pull Request, please ensure the full unit test and repository security hygiene suite passes:

```bash
bash -n bot_ctl.sh
python -m mypy
python -m unittest discover -s tests -t . -v
```

CI runs the suite on Python 3.11 and 3.12. To report a security or privacy issue, use [the private reporting instructions](SECURITY.md). For a public bug report, include a minimal fictional timetable and what you expected to see.

Please add or update unit tests in `tests/` whenever you fix a bug or introduce new parsing/calendar logic.

## 3. Coding & Privacy Guidelines / 程式碼與隱私規範

- **Python Version**: Target Python 3.11+ with type annotations where practical.
- **Zero Real Personal Data**: Never commit real student timetables, student IDs, real teacher names/codes, private `.env` files, or `.db` files. Use anonymized/fictional examples (see `examples/timetable.example.json`).
- **Trilingual Parity**: New user-facing strings should be added to `i18n.py` (or localized across `zh-Hant`, `zh-Hans`, and `en`) so all three languages stay consistent.
- **Security First**: Any new outbound HTTP fetch must go through `ssrf_guard.py` rather than raw `urllib`/`requests` calls.
- **Zero Paid External Dependencies**: Keep the bot self-contained and free to host with no required paid APIs.

## 4. Submitting a Pull Request / 提交 Pull Request

1. Fork the repository and create a descriptive feature branch (`git checkout -b fix/pdf-header-edge-case`).
2. Keep commits focused and use clear commit messages (e.g., `feat: ...`, `fix: ...`, `docs: ...`).
3. Run `python -m unittest discover -s tests -t . -v` and confirm all tests pass.
4. Open a Pull Request describing the motivation, behavior change, and test coverage.

## 5. Community Standards / 社群行為準則

Please follow our [Code of Conduct](CODE_OF_CONDUCT.md) in all issues, discussions, and pull requests.
