# Security Policy / 安全漏洞披露政策

## Supported Versions / 支援版本

| Version | Supported |
| ------- | --------- |
| Latest `main` | Receives fixes |
| Older snapshots and tags | Update to the latest reviewed revision |

## Reporting a Vulnerability / 回報安全漏洞

If you discover a security vulnerability in **HK Cycle Timetable Bot** — such as an SSRF bypass in `ssrf_guard.py`, SQLite injection/data-isolation issue, PDF parser denial-of-service, or Discord permission flaw — **please do NOT disclose it in a public GitHub Issue or Pull Request.**

Use **Security → Report a vulnerability** on this repository when available. If the button is missing, ask the maintainer to [enable private reporting](https://docs.github.com/en/code-security/how-tos/report-and-fix-vulnerabilities/configure-vulnerability-reporting/configure-for-a-repository) without describing the issue in public. For an incident on a particular instance, contact its operator privately.

請透過倉庫的 **Security → Report a vulnerability** 私下回報。若未見按鈕，可先要求維護者開啟私下回報功能。請勿在公開留言張貼漏洞細節、真實課表、邀請碼、備份、伺服器日誌或私密網址。

Please include:
1. A clear description of the vulnerability and affected component/file.
2. Minimal reproduction steps using synthetic data on an instance you control. Keep credentials, actual schedules and personal data out of reports.
3. Potential impact and any suggested remediation.

We aim to acknowledge reports within **72 hours** and release a fix as promptly as possible.

## For operators / 自部署須知

- Keep `.env`, the SQLite database, its backups and logs out of public repositories and support attachments. If a token is exposed, rotate it with the provider.
- Use a separate development bot for tests. Keep privileged intents off. Run a single bot process against each database.
- Review [backup retention](PRIVACY.md#export-and-deletion) before restoring a database. Check for profiles deleted since the backup before restarting reminders.
- Cross-instance invitations default to off. Follow the [node setup guide](docs/network.md#operator-quick-start). Use a dedicated credential for each writer and destination. Treat codes, node databases, request bodies and subscription credentials as sensitive. Only trust operators who may read the shared data and provide class updates. A directory can see a code and use it to fetch a copy.

## Built-In Security Controls / 內建安全防線

- **SSRF Protection (`ssrf_guard.py`)**: HTTPS-only (port 443), DNS-pinned socket connections preventing TOCTOU rebinding, per-hop private/loopback/link-local/metadata IP blocking, max 3 redirects, strict timeout and byte caps.
- **Least-Privilege Discord Bot**: No `message_content` privileged intent, no Administrator permissions required, owner-bound interactive views, and per-user rate limiting.
- **Local-Only Parsing**: Uploaded PDF files (capped at 2 MB and 3 pages) are parsed strictly in memory and never forwarded to third-party APIs.
