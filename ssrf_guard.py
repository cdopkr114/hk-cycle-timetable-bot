#!/usr/bin/env python3
"""
ssrf_guard.py
Hardened HTTPS-only fetcher with DNS-level SSRF protection, per-redirect IP
re-validation, strict timeout/size caps, and Cloudflare/login-wall diagnostics.
"""

from __future__ import annotations

import ipaddress
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Final

ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"https"})
ALLOWED_PORTS: Final[frozenset[int | None]] = frozenset({None, 443})
MAX_REDIRECTS: Final[int] = 3
DEFAULT_TIMEOUT_SECONDS: Final[int] = 10
MAX_HTML_BYTES: Final[int] = 2 * 1024 * 1024   # 2 MB
MAX_ICS_BYTES: Final[int] = 5 * 1024 * 1024    # 5 MB

USER_AGENT: Final[str] = "Mozilla/5.0 (compatible; HKCycleTimetableBot/2.0)"

CLOUDFLARE_SIGNATURES: Final[tuple[str, ...]] = (
    "just a moment...",
    "attention required! | cloudflare",
    "cf-browser-verification",
    "__cf_chl_",
    "challenge-platform",
    "enable javascript and cookies to continue",
)

LOGIN_WALL_SIGNATURES: Final[tuple[str, ...]] = (
    "eclass",
    "intranet login",
    "member login",
    "student login",
    "please sign in",
    "登入內聯網",
    "學生登入",
)


class SSRFBlockedError(ValueError):
    """Raised when a URL fails scheme, hostname, port, or public-IP validation."""


class FetchBlockedError(RuntimeError):
    """Raised when a remote school server blocks automated access (Cloudflare/login/timeout)."""

    def __init__(self, reason_code: str, message: str) -> None:
        super().__init__(message)
        self.reason_code = reason_code


@dataclass(frozen=True)
class SafeFetchResult:
    final_url: str
    status: int
    content_type: str
    body: str


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address is private, loopback, link-local, CGNAT, or otherwise non-public."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped

    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in ipaddress.IPv4Network("100.64.0.0/10"):
            return True
        if ip_obj in ipaddress.IPv4Network("198.18.0.0/15"):
            return True

    return not ip_obj.is_global


def validate_public_https_url(url: str, *, resolve_dns: bool = True) -> str:
    """
    Validate that *url* is a clean public https:// URL with no embedded credentials,
    only port 443, and (when resolve_dns=True) resolves exclusively to global public IPs.
    """
    cleaned = (url or "").strip()
    if not cleaned:
        raise SSRFBlockedError("網址不能為空。")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned):
        raise SSRFBlockedError("網址包含非法控制字元。")

    parsed = urllib.parse.urlsplit(cleaned)
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFBlockedError("基於安全原則，僅允許公開的 https:// 網址。")
    if parsed.username or parsed.password:
        raise SSRFBlockedError("禁止在網址內嵌入帳號或密碼憑證。")
    if not parsed.hostname:
        raise SSRFBlockedError("網址缺少有效的主機名稱。")

    try:
        port = parsed.port
    except ValueError as err:
        raise SSRFBlockedError("網址埠號格式無效。") from err
    if port not in ALLOWED_PORTS:
        raise SSRFBlockedError("僅允許標準 HTTPS（443）連接埠。")

    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in {"localhost", "localhost.localdomain"} or host.endswith(".local") or host.endswith(".internal"):
        raise SSRFBlockedError("基於防 SSRF 安全防護，已封鎖本機或內網主機名稱。")

    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise SSRFBlockedError("基於防 SSRF 安全防護，已封鎖私有／保留 IP 位址。")
        return cleaned

    if resolve_dns:
        try:
            addr_infos = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except socket.gaierror as err:
            raise SSRFBlockedError(f"無法解析網域 `{host}`，請檢查網址是否正確。") from err

        if not addr_infos:
            raise SSRFBlockedError(f"網域 `{host}` 未回傳任何有效 IP 位址。")

        for info in addr_infos:
            raw_ip = info[4][0]
            raw_ip = raw_ip.split("%", 1)[0]
            ip_obj = ipaddress.ip_address(raw_ip)
            if _is_disallowed_ip(ip_obj):
                raise SSRFBlockedError("基於防 SSRF 安全防護，目標網域解析到非公開／內網 IP，已拒絕連線。")

    return cleaned


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce SSRF validation on every redirect hop and cap maximum hops."""

    def __init__(self, max_redirects: int = MAX_REDIRECTS) -> None:
        super().__init__()
        self._max_redirects = max_redirects
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        self._hops += 1
        if self._hops > self._max_redirects:
            raise SSRFBlockedError(f"重新導向次數超過安全上限（{self._max_redirects} 次）。")
        absolute_next = urllib.parse.urljoin(req.full_url, newurl)
        validate_public_https_url(absolute_next, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, absolute_next)


def detect_blocked_page(body: str, status: int = 200, headers: dict[str, str] | None = None) -> str | None:
    """
    Detect Cloudflare anti-bot challenges or school intranet login walls.
    Returns a reason code ('cloudflare' | 'login_wall') or None.
    """
    low = (body or "").lower()
    hdrs = {k.lower(): v.lower() for k, v in (headers or {}).items()}
    has_cf_hdr = "cf-ray" in hdrs or "cloudflare" in hdrs.get("server", "")

    if any(sig in low for sig in CLOUDFLARE_SIGNATURES):
        return "cloudflare"
    if status in (403, 503) and has_cf_hdr:
        return "cloudflare"

    if "calendar.google.com" not in low and ".ics" not in low:
        if any(sig in low for sig in LOGIN_WALL_SIGNATURES):
            return "login_wall"
    return None


def safe_fetch_text(
    url: str,
    *,
    timeout: int = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_HTML_BYTES,
) -> SafeFetchResult:
    """
    Fetch a public HTTPS resource with full SSRF validation, bounded streaming read,
    and friendly Cloudflare/intranet diagnostics.
    """
    validated_url = validate_public_https_url(url, resolve_dns=True)
    opener = urllib.request.build_opener(_SafeRedirectHandler(max_redirects=MAX_REDIRECTS))
    req = urllib.request.Request(
        validated_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/calendar,text/html,application/javascript,*/*;q=0.8",
            "Accept-Language": "zh-HK,zh-TW;q=0.9,en;q=0.8",
        },
    )

    try:
        with opener.open(req, timeout=timeout) as resp:
            final_url = resp.geturl()
            validate_public_https_url(final_url, resolve_dns=True)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = resp.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise FetchBlockedError(
                        "too_large",
                        f"目標檔案大小超過安全上限（{max_bytes // (1024 * 1024)} MB）。",
                    )
                chunks.append(chunk)

            raw_bytes = b"".join(chunks)
            body = raw_bytes.decode("utf-8", errors="replace")
            hdr_dict = dict(resp.headers.items())
            blocked = detect_blocked_page(body, status=getattr(resp, "status", 200), headers=hdr_dict)
            if blocked == "cloudflare":
                raise FetchBlockedError(
                    "cloudflare",
                    "該學校官網啟用了 Cloudflare 防爬蟲盾，無法自動抓取公開日曆；建議改用「📆 離線循環周推算」或直接貼上公開 `.ics` 連結。",
                )
            if blocked == "login_wall":
                raise FetchBlockedError(
                    "login_wall",
                    "該網址看起來需要登入學校內聯網（如 eClass），沒有公開校曆源；建議直接使用「📆 離線循環周推算」，一樣精準又免密碼！",
                )

            return SafeFetchResult(
                final_url=final_url,
                status=int(getattr(resp, "status", 200)),
                content_type=str(resp.headers.get("Content-Type", "")),
                body=body,
            )
    except (SSRFBlockedError, FetchBlockedError):
        raise
    except urllib.error.HTTPError as err:
        err_body = ""
        try:
            err_body = err.read(32768).decode("utf-8", errors="replace")
        except Exception:
            pass
        err_hdrs = dict(err.headers.items()) if err.headers else {}
        if detect_blocked_page(err_body, status=err.code, headers=err_hdrs) == "cloudflare":
            raise FetchBlockedError(
                "cloudflare",
                "該學校官網啟用了 Cloudflare 防爬蟲盾（HTTP 403/503），建議直接使用「📆 離線循環周推算」或直接貼上公開 `.ics` 連結。",
            ) from err
        if err.code in (401, 403):
            raise FetchBlockedError(
                "forbidden",
                f"學校伺服器拒絕訪問（HTTP {err.code}），可能屬於內網頁面或防爬蟲限制；建議改用「📆 離線循環周推算」。",
            ) from err
        raise FetchBlockedError("http_error", f"抓取失敗（HTTP {err.code}）：{err.reason}") from err
    except urllib.error.URLError as err:
        raise FetchBlockedError("network_error", f"無法連線至目標網站：{err.reason}") from err
    except TimeoutError as err:
        raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。") from err
