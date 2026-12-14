# Security Policy / 安全漏洞披露政策

## Supported Versions / 支援版本

| Version | Supported |
| ------- | --------- |
| `1.x` (`main`) | ✅ Active security fixes |
| `< 1.0` | ❌ Unsupported |

## Reporting a Vulnerability / 回報安全漏洞

If you discover a security vulnerability in **HK Cycle Timetable Bot** — such as an SSRF bypass in `ssrf_guard.py`, SQLite injection/data-isolation issue, PDF parser denial-of-service, or Discord permission flaw — **please do NOT disclose it in a public GitHub Issue or Pull Request.**

Instead, please report it privately via **GitHub Private Vulnerability Reporting** (`Security` tab → **Report a vulnerability** on this repository).

Please include:
1. A clear description of the vulnerability and affected component/file.
2. Minimal reproduction steps or proof-of-concept payload (without targeting real school websites or third-party infrastructure).
3. Potential impact and any suggested remediation.

We aim to acknowledge reports within **72 hours** and release a fix as promptly as possible.

## Built-In Security Controls / 內建安全防線

- **SSRF Protection (`ssrf_guard.py`)**: HTTPS-only (port 443), DNS-pinned socket connections preventing TOCTOU rebinding, per-hop private/loopback/link-local/metadata IP blocking, max 3 redirects, strict timeout and byte caps.
- **Least-Privilege Discord Bot**: No `message_content` privileged intent, no Administrator permissions required, owner-bound interactive views, and per-user rate limiting.
- **Local-Only Parsing**: Uploaded PDF files (capped at 2 MB and 3 pages) are parsed strictly in memory and never forwarded to third-party APIs.
