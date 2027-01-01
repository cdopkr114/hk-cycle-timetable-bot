#!/usr/bin/env python3
"""
ssrf_guard.py
Hardened HTTPS-only fetcher with zero-TOCTOU DNS-pinned connections, per-redirect
public-IP validation, strict timeout/size caps, and Cloudflare/login-wall diagnostics.
"""

from __future__ import annotations

import http.client
import ipaddress
import re
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final

ALLOWED_SCHEMES: Final[frozenset[str]] = frozenset({"https"})
ALLOWED_PORTS: Final[frozenset[int | None]] = frozenset({None, 443})
MAX_REDIRECTS: Final[int] = 3
DEFAULT_TIMEOUT_SECONDS: Final[int] = 10
MAX_HTML_BYTES: Final[int] = 2 * 1024 * 1024   # 2 MB
MAX_ICS_BYTES: Final[int] = 5 * 1024 * 1024    # 5 MB

USER_AGENT: Final[str] = (
    "Mozilla/5.0 (compatible; HKCycleTimetableBot/1.0; "
    "+https://github.com/cdopkr114/hk-cycle-timetable-bot)"
)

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

    if isinstance(ip_obj, ipaddress.IPv6Address) and getattr(ip_obj, "is_site_local", False):
        return True

    if isinstance(ip_obj, ipaddress.IPv4Address):
        if ip_obj in ipaddress.IPv4Network("100.64.0.0/10"):
            return True
        if ip_obj in ipaddress.IPv4Network("192.88.99.0/24"):
            return True
        if ip_obj in ipaddress.IPv4Network("198.18.0.0/15"):
            return True
    else:
        if ip_obj in ipaddress.IPv6Network("2001:20::/28"):
            return True
        if ip_obj in ipaddress.IPv6Network("3fff::/20"):
            return True

    return not ip_obj.is_global


def _normalize_and_check_host(raw_host: str) -> str:
    """Reject whitespace/backslashes, convert IDNA to ASCII first, then enforce hostname blocklist."""
    candidate = (raw_host or "").strip().strip("[]")
    if not candidate or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in candidate):
        raise SSRFBlockedError("網址包含無效的主機名稱字元。")
    if ":" in candidate:
        ascii_host = candidate.lower()
    else:
        try:
            ascii_host = candidate.encode("idna").decode("ascii").lower()
        except UnicodeError as err:
            raise SSRFBlockedError("網址網域格式無效。") from err
    ascii_host = ascii_host.rstrip(".")
    if not ascii_host or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 or ch == "\\" for ch in ascii_host):
        raise SSRFBlockedError("網址包含無效的主機名稱字元。")
    if (
        ascii_host in {"localhost", "localhost.localdomain"}
        or ascii_host.endswith((".localhost", ".localhost.localdomain", ".local", ".internal"))
    ):
        raise SSRFBlockedError("基於防 SSRF 安全防護，已封鎖本機或內網主機名稱。")
    return ascii_host


def _parse_literal_ip(host: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """Parse standard IP literals AND non-standard IPv4 shorthands (127.1, 0x7f000001, 2130706433)."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    if ":" not in host:
        try:
            packed = socket.inet_aton(host)
            return ipaddress.IPv4Address(packed)
        except OSError:
            pass
    return None


def _resolve_and_verify_public_ips(host: str, port: int = 443) -> list[tuple[int, str]]:
    """
    Resolve *host* and verify that every returned A/AAAA record is a global public IP.
    Returns deduplicated [(socket_family, ip_str), ...].
    """
    clean_host = _normalize_and_check_host(host)
    literal_ip = _parse_literal_ip(clean_host)

    if literal_ip is not None:
        if _is_disallowed_ip(literal_ip):
            raise SSRFBlockedError("基於防 SSRF 安全防護，已封鎖私有／保留 IP 位址。")
        fam = socket.AF_INET6 if isinstance(literal_ip, ipaddress.IPv6Address) else socket.AF_INET
        return [(fam, str(literal_ip))]

    try:
        addr_infos = socket.getaddrinfo(clean_host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as err:
        raise SSRFBlockedError(f"無法解析網域 `{clean_host}`，請檢查網址是否正確。") from err

    if not addr_infos:
        raise SSRFBlockedError(f"網域 `{clean_host}` 未回傳任何有效 IP 位址。")

    verified: list[tuple[int, str]] = []
    seen: set[str] = set()
    for info in addr_infos:
        fam = info[0]
        raw_ip = info[4][0].split("%", 1)[0]
        ip_obj = ipaddress.ip_address(raw_ip)
        if _is_disallowed_ip(ip_obj):
            raise SSRFBlockedError("基於防 SSRF 安全防護，目標網域解析到非公開／內網 IP，已拒絕連線。")
        if raw_ip not in seen:
            seen.add(raw_ip)
            verified.append((fam, raw_ip))

    return verified


def _normalize_request_url(url: str) -> str:
    """Percent-encode non-ASCII characters and spaces in URL path/query for http.client safety."""
    parsed = urllib.parse.urlsplit(url)
    host_netloc = parsed.netloc
    if parsed.hostname:
        ascii_host = _normalize_and_check_host(parsed.hostname)
        if ":" in ascii_host and not ascii_host.startswith("["):
            ascii_host = f"[{ascii_host}]"
        host_netloc = f"{ascii_host}:{parsed.port}" if parsed.port else ascii_host
    safe_path = urllib.parse.quote(parsed.path, safe="/:@!$&'()*+,;=-._~%")
    safe_query = urllib.parse.quote(parsed.query, safe="=&/:@!$'()*+,;?-._~%")
    return urllib.parse.urlunsplit((parsed.scheme.lower(), host_netloc, safe_path, safe_query, ""))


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

    try:
        parsed = urllib.parse.urlsplit(cleaned)
    except ValueError as err:
        raise SSRFBlockedError("網址格式無效。") from err
    scheme = parsed.scheme.lower()
    if scheme not in ALLOWED_SCHEMES:
        raise SSRFBlockedError("基於安全原則，僅允許公開的 https:// 網址。")
    if parsed.username is not None or parsed.password is not None:
        raise SSRFBlockedError("禁止在網址內嵌入帳號或密碼憑證。")
    if not parsed.hostname:
        raise SSRFBlockedError("網址缺少有效的主機名稱。")

    try:
        port = parsed.port
    except ValueError as err:
        raise SSRFBlockedError("網址埠號格式無效。") from err
    if port not in ALLOWED_PORTS:
        raise SSRFBlockedError("僅允許標準 HTTPS（443）連接埠。")

    host = _normalize_and_check_host(parsed.hostname)

    if resolve_dns:
        _resolve_and_verify_public_ips(host, 443)
    else:
        literal_ip = _parse_literal_ip(host)
        if literal_ip is not None and _is_disallowed_ip(literal_ip):
            raise SSRFBlockedError("基於防 SSRF 安全防護，已封鎖私有／保留 IP 位址。")

    return _normalize_request_url(cleaned)


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """
    HTTPSConnection that resolves DNS once, validates every IP against SSRF rules,
    and connects directly to the verified IP while preserving SNI and cert hostname checks.
    Eliminates DNS-rebinding TOCTOU between URL validation and socket connect.
    """

    def __init__(self, *args, deadline: float | None = None, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._deadline = deadline

    def _remaining_timeout(self) -> float | None:
        if self._deadline is None:
            return self.timeout
        rem = self._deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("request deadline exceeded")
        if self.timeout is not None:
            return min(float(self.timeout), rem)
        return rem

    def connect(self) -> None:
        port = self.port or 443
        if port != 443:
            raise SSRFBlockedError("僅允許標準 HTTPS（443）連接埠。")
        verified_ips = _resolve_and_verify_public_ips(self.host, port)

        last_err: OSError | None = None
        raw_sock: socket.socket | None = None
        for fam, ip_str in verified_ips:
            rem = self._remaining_timeout()
            s = socket.socket(fam, socket.SOCK_STREAM)
            if rem is not None:
                s.settimeout(rem)
            try:
                target_addr = (ip_str, port, 0, 0) if fam == socket.AF_INET6 else (ip_str, port)
                s.connect(target_addr)
                raw_sock = s
                break
            except TimeoutError as err:
                last_err = err
                s.close()
                if self._deadline is not None and time.monotonic() >= self._deadline:
                    raise
            except OSError as err:
                last_err = err
                s.close()

        if raw_sock is None:
            raise last_err or OSError(f"無法連線至 {self.host}:{port}")

        sni_hostname = self.host.strip("[]").rstrip(".")
        rem = self._remaining_timeout()
        if rem is not None:
            raw_sock.settimeout(rem)
        try:
            self.sock = self._context.wrap_socket(raw_sock, server_hostname=sni_hostname)
        except Exception:
            raw_sock.close()
            raise


class _PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, context: ssl.SSLContext | None = None, *, deadline: float | None = None) -> None:
        super().__init__(context=context or ssl.create_default_context())
        self._deadline = deadline

    def https_open(self, req: urllib.request.Request):
        def _conn_factory(host: str, port: int | None = None, **kwargs):
            return _PinnedHTTPSConnection(host, port=port, deadline=self._deadline, **kwargs)

        return self.do_open(_conn_factory, req, context=self._context)


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Enforce SSRF validation on every redirect hop, cap hops, and avoid unbounded fp.read()."""

    def __init__(
        self, max_redirects: int = MAX_REDIRECTS, *, deadline: float | None = None,
        is_excluded: Callable[[str], bool] | None = None,
    ) -> None:
        super().__init__()
        self._max_redirects = max_redirects
        self._is_excluded = is_excluded
        self._deadline = deadline
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if self._deadline is not None and time.monotonic() >= self._deadline:
            raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。")
        self._hops += 1
        if self._hops > self._max_redirects:
            raise SSRFBlockedError(f"重新導向次數超過安全上限（{self._max_redirects} 次）。")
        absolute_next = urllib.parse.urljoin(req.full_url, newurl)
        if self._is_excluded and self._is_excluded(absolute_next):
            raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
        safe_next = validate_public_https_url(absolute_next, resolve_dns=True)
        if self._is_excluded and safe_next != absolute_next and self._is_excluded(safe_next):
            raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
        return super().redirect_request(req, fp, code, msg, headers, safe_next)

    def http_error_302(self, req, fp, code, msg, headers):
        if "location" in headers:
            newurl = headers["location"]
        elif "uri" in headers:
            newurl = headers["uri"]
        else:
            fp.close()
            return None

        try:
            urlparts = urllib.parse.urlsplit(newurl)
        except ValueError as err:
            fp.close()
            raise SSRFBlockedError("重新導向網址格式無效。") from err
        if urlparts.scheme.lower() not in ("http", "https", "ftp", ""):
            fp.close()
            raise SSRFBlockedError("重新導向使用了不支援的協定。")

        try:
            new = self.redirect_request(req, fp, code, msg, headers, newurl)
        except Exception:
            fp.close()
            raise
        if new is None:
            fp.close()
            return None

        visited = getattr(req, "redirect_dict", {})
        if visited.get(new.full_url, 0) >= 4:
            fp.close()
            raise urllib.error.HTTPError(
                req.full_url,
                code,
                self.inf_msg + msg,
                headers,
                fp,
            )
        new.redirect_dict = dict(visited)
        new.redirect_dict[new.full_url] = new.redirect_dict.get(new.full_url, 0) + 1

        # Close redirect body immediately without unbounded fp.read() to prevent OOM
        fp.close()

        next_timeout = req.timeout
        if self._deadline is not None:
            rem = self._deadline - time.monotonic()
            if rem <= 0:
                raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。")
            next_timeout = min(float(next_timeout), rem) if next_timeout is not None else rem
        return self.parent.open(new, timeout=next_timeout)

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def detect_blocked_page(body: str, status: int = 200, headers: dict[str, str] | None = None) -> str | None:
    """
    Detect Cloudflare anti-bot challenges or dedicated school intranet login walls.
    Avoids false positives on normal public HK school websites that merely have an
    'eClass' or 'Student Login' navigation link in their header/footer.
    Returns a reason code ('cloudflare' | 'login_wall') or None.
    """
    text = body or ""
    low = text.lower()
    hdrs = {k.lower(): v.lower() for k, v in (headers or {}).items()}
    ct_low = hdrs.get("content-type", "")
    has_cf_hdr = "cf-ray" in hdrs or "cloudflare" in hdrs.get("server", "")

    # Skip heuristic checks for static JS/CSS assets served normally with 200
    if status == 200 and any(tok in ct_low for tok in ("javascript", "ecmascript", "text/css")):
        return None

    title_m = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
    title_low = title_m.group(1).lower() if title_m else ""

    # Check Cloudflare anti-bot challenges first so a ".ics" substring in a URL/body cannot bypass them
    hard_cf_sigs = tuple(sig for sig in CLOUDFLARE_SIGNATURES if sig != "challenge-platform")
    if any(sig in low for sig in hard_cf_sigs):
        return "cloudflare"
    if status in (403, 503) and (has_cf_hdr or "challenge-platform" in low):
        return "cloudflare"
    if "challenge-platform" in low and any(
        kw in title_low for kw in ("just a moment", "attention required", "cloudflare")
    ):
        return "cloudflare"

    # Never flag a real public iCalendar payload
    if status == 200 and "begin:vcalendar" in low:
        return None

    has_pw_input = bool(re.search(r"<input[^>]+type\s*=\s*['\"]?password", text, re.I))
    has_login_sig = any(sig in low for sig in LOGIN_WALL_SIGNATURES)
    if not has_login_sig:
        return None

    # Allow public pages exposing Google Calendar / .ics links unless it's an error status or password form
    if (
        status not in (401, 403, 503)
        and not (has_pw_input and len(text) < 30000)
        and (
            "calendar.google.com" in low
            or "google.com/calendar" in low
            or ".ics" in low
        )
    ):
        return None

    title_is_login = any(
        kw in title_low for kw in ("login", "sign in", "eclass", "intranet", "登入", "內聯網")
    )
    has_cal_link = any(kw in low for kw in ("calendar", "校曆", "校历", "行事曆", "行事历"))
    has_external_script = bool(re.search(r"<script[^>]+src\s*=", text, re.I))
    has_form = bool(re.search(r"<form\b", text, re.I))
    has_non_login_title = bool(title_low.strip()) and not title_is_login

    if title_is_login:
        return "login_wall"
    if has_pw_input and len(text) < 30000:
        return "login_wall"
    if len(text) < 4000 and not has_cal_link:
        if has_non_login_title and has_external_script and not has_form:
            return None
        return "login_wall"
    return None


def _decode_response_bytes(raw_bytes: bytes, content_type: str = "") -> str:
    """Decode HTTP response bytes using declared charset (supporting HK Big5/GBK sites) with safe UTF-8 fallback."""
    ct_low = (content_type or "").lower()
    # RFC 5545 allows folding in the middle of a multi-byte UTF-8 sequence; unfold at byte level first for iCalendar
    if "text/calendar" in ct_low or b"BEGIN:VCALENDAR" in raw_bytes[:512]:
        raw_bytes = re.sub(rb"\r?\n[ \t]", b"", raw_bytes)
    charset = ""
    m_hdr = re.search(r"charset\s*=\s*['\"]?([A-Za-z0-9._-]+)", content_type or "", re.I)
    if m_hdr:
        charset = m_hdr.group(1).strip().lower()
    else:
        head = raw_bytes[:2048].decode("ascii", errors="ignore")
        m_meta = re.search(r"<meta[^>]+charset\s*=\s*['\"]?\s*([A-Za-z0-9._-]+)", head, re.I)
        if m_meta:
            charset = m_meta.group(1).strip().lower()

    alias_map = {
        "utf8": "utf-8",
        "utf-8": "utf-8",
        "big5": "big5hkscs",
        "big-5": "big5hkscs",
        "big5-hkscs": "big5hkscs",
        "gb2312": "gb18030",
        "gbk": "gb18030",
        "gb18030": "gb18030",
    }
    norm_cs = alias_map.get(charset, charset)
    if norm_cs and norm_cs != "utf-8":
        try:
            return raw_bytes.decode(norm_cs, errors="replace")
        except (LookupError, UnicodeError):
            pass

    try:
        return raw_bytes.decode("utf-8-sig")
    except UnicodeDecodeError:
        for fb_enc in ("big5hkscs", "gb18030"):
            try:
                return raw_bytes.decode(fb_enc)
            except UnicodeDecodeError:
                continue
        return raw_bytes.decode("utf-8", errors="replace")


def _decompress_bounded(raw_bytes: bytes, content_encoding: str, max_bytes: int) -> bytes:
    """Safely stream-decompress gzip/deflate responses (incl. multi-member RFC 1952 gzip) while enforcing max_bytes."""
    enc = (content_encoding or "").strip().lower()
    if not enc or enc == "identity":
        return raw_bytes

    if enc in ("gzip", "x-gzip"):
        out_parts: list[bytes] = []
        total_out = 0
        remaining = raw_bytes
        while remaining:
            budget = max_bytes + 1 - total_out
            if budget <= 0:
                raise FetchBlockedError(
                    "too_large",
                    f"目標檔案解壓後大小超過安全上限（{max_bytes // (1024 * 1024)} MB）。",
                )
            decomp = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                chunk = decomp.decompress(remaining, max_length=budget)
                total_out += len(chunk)
                if total_out <= max_bytes:
                    tail = decomp.flush()
                    total_out += len(tail)
                    chunk += tail
            except zlib.error as err:
                raise FetchBlockedError("network_error", "回應 gzip 解壓失敗。") from err
            if total_out > max_bytes:
                raise FetchBlockedError(
                    "too_large",
                    f"目標檔案解壓後大小超過安全上限（{max_bytes // (1024 * 1024)} MB）。",
                )
            out_parts.append(chunk)
            if not decomp.eof:
                raise FetchBlockedError("network_error", "回應 gzip 資料不完整。")
            nxt = decomp.unused_data.lstrip(b"\x00")
            if not nxt or len(nxt) >= len(remaining):
                break
            remaining = nxt
        return b"".join(out_parts)

    if enc == "deflate":
        decomp = zlib.decompressobj(zlib.MAX_WBITS)
        try:
            out = decomp.decompress(raw_bytes, max_length=max_bytes + 1)
            if len(out) <= max_bytes:
                out += decomp.flush()
        except zlib.error:
            try:
                decomp = zlib.decompressobj(-zlib.MAX_WBITS)
                out = decomp.decompress(raw_bytes, max_length=max_bytes + 1)
                if len(out) <= max_bytes:
                    out += decomp.flush()
            except zlib.error as err2:
                raise FetchBlockedError("network_error", f"回應解壓失敗：{err2}") from err2
        if len(out) > max_bytes:
            raise FetchBlockedError(
                "too_large",
                f"目標檔案解壓後大小超過安全上限（{max_bytes // (1024 * 1024)} MB）。",
            )
        if not decomp.eof:
            raise FetchBlockedError("network_error", "回應 deflate 資料不完整。")
        if decomp.unused_data:
            raise FetchBlockedError("network_error", "回應 deflate 資料包含異常尾隨內容。")
        return out

    raise FetchBlockedError("network_error", f"不支援的回應壓縮格式：{enc[:24]}")


def _read_bounded_with_deadline(stream: Any, max_bytes: int, deadline: float, *, raise_on_limit: bool = True) -> bytes:
    """Read bytes incrementally using read1() so slow-drip responses cannot bypass the global deadline."""
    chunks: list[bytes] = []
    total = 0
    read1_fn = getattr(stream, "read1", None)
    while True:
        rem = deadline - time.monotonic()
        if rem <= 0:
            if raise_on_limit:
                raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。")
            break
        raw_fp = getattr(stream, "fp", None)
        raw_obj = getattr(raw_fp, "raw", None)
        sock = getattr(raw_obj, "_sock", None)
        if sock is not None and hasattr(sock, "settimeout"):
            try:
                sock.settimeout(rem)
            except OSError:
                pass
        to_read = min(65536, max_bytes + 1 - total) if raise_on_limit else min(8192, max_bytes - total)
        if to_read <= 0:
            break
        chunk = read1_fn(to_read) if callable(read1_fn) else stream.read(to_read)
        if not chunk:
            if raise_on_limit:
                rem_len = getattr(stream, "length", None)
                if isinstance(rem_len, int) and rem_len > 0:
                    raise FetchBlockedError("network_error", "目標網站回應中斷，資料不完整。")
            break
        total += len(chunk)
        if total > max_bytes:
            if raise_on_limit:
                raise FetchBlockedError(
                    "too_large",
                    f"目標檔案大小超過安全上限（{max_bytes // (1024 * 1024)} MB）。",
                )
            chunks.append(chunk[: max_bytes - (total - len(chunk))])
            break
        chunks.append(chunk)
    return b"".join(chunks)


def post_network_json(
    origin: str, data: bytes, *, token: str = "", max_bytes: int, timeout: float = 6.0,
) -> bytes:
    """Send an HKTT request to a configured origin. Never redirect a credential."""
    url = urllib.parse.urlsplit(validate_public_https_url(origin, resolve_dns=False))
    if not url.hostname or url.path not in ("", "/") or url.query or url.fragment:
        raise SSRFBlockedError("Expected a single HTTPS origin")
    if len(data) > max_bytes:
        raise ValueError("Request too large")
    deadline = time.monotonic() + timeout
    conn = _PinnedHTTPSConnection(url.hostname, port=443, timeout=timeout, deadline=deadline)
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT, "Accept": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    try:
        conn.request("POST", "/v1/hktt", body=data, headers=headers)
        with conn.getresponse() as response:
            if response.status >= 500 or response.status == 429:
                raise ConnectionError("HKTT service unavailable")
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ValueError("Invalid HKTT response")
            return _read_bounded_with_deadline(response, max_bytes, deadline)
    except SSRFBlockedError as exc:
        if isinstance(exc.__cause__, socket.gaierror):
            raise ConnectionError("HKTT DNS unavailable") from exc
        raise
    except http.client.HTTPException as exc:
        raise ConnectionError("HKTT transport failed") from exc
    finally:
        conn.close()


def safe_fetch_text(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    max_bytes: int = MAX_HTML_BYTES,
    is_excluded: Callable[[str], bool] | None = None,
) -> SafeFetchResult:
    """
    Fetch a public HTTPS resource with zero-TOCTOU DNS-pinned SSRF protection,
    bounded streaming read, global deadline, and friendly Cloudflare/intranet diagnostics.
    """
    deadline = time.monotonic() + max(0.5, float(timeout))
    if is_excluded and is_excluded(url):
        raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
    validated_url = validate_public_https_url(url, resolve_dns=True)
    if is_excluded and validated_url != url and is_excluded(validated_url):
        raise FetchBlockedError("opt_out", "此網站已退出校曆目錄。")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({}),
        _PinnedHTTPSHandler(deadline=deadline),
        _SafeRedirectHandler(max_redirects=MAX_REDIRECTS, deadline=deadline, is_excluded=is_excluded),
    )
    req = urllib.request.Request(
        validated_url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/calendar,text/html,application/javascript,*/*;q=0.8",
            "Accept-Language": "zh-HK,zh-TW;q=0.9,en;q=0.8",
        },
    )

    try:
        rem_open = deadline - time.monotonic()
        if rem_open <= 0:
            raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。")
        with opener.open(req, timeout=min(float(timeout), rem_open)) as resp:
            final_url = resp.geturl()
            validate_public_https_url(final_url, resolve_dns=False)
            raw_bytes = _read_bounded_with_deadline(resp, max_bytes, deadline, raise_on_limit=True)
            content_encoding = str(resp.headers.get("Content-Encoding", ""))
            raw_bytes = _decompress_bounded(raw_bytes, content_encoding, max_bytes)
            content_type = str(resp.headers.get("Content-Type", ""))
            body = _decode_response_bytes(raw_bytes, content_type)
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
                content_type=content_type,
                body=body,
            )
    except (SSRFBlockedError, FetchBlockedError):
        raise
    except urllib.error.HTTPError as err:
        err_body = ""
        err_hdrs = dict(err.headers.items()) if err.headers else {}
        try:
            err_raw = _read_bounded_with_deadline(err, 32768, deadline, raise_on_limit=False)
            err_enc = str(err.headers.get("Content-Encoding", "")) if err.headers else ""
            if err_raw and err_enc:
                try:
                    err_raw = _decompress_bounded(err_raw, err_enc, 32768)
                except FetchBlockedError:
                    pass
            err_ct = str(err.headers.get("Content-Type", "")) if err.headers else ""
            err_body = _decode_response_bytes(err_raw, err_ct) if err_raw else ""
        except Exception:
            pass
        finally:
            try:
                err.close()
            except Exception:
                pass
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
        raise FetchBlockedError("http_error", f"抓取失敗（HTTP {err.code}）。") from err
    except urllib.error.URLError as err:
        if isinstance(err.reason, SSRFBlockedError):
            raise err.reason from err
        if isinstance(err.reason, FetchBlockedError):
            raise err.reason from err
        if isinstance(err.reason, TimeoutError):
            raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。") from err
        raise FetchBlockedError("network_error", "無法連線至目標網站。") from err
    except TimeoutError as err:
        raise FetchBlockedError("timeout", "連線逾時，學校官網回應過慢或暫時無法存取。") from err
    except (http.client.HTTPException, UnicodeError, OSError) as err:
        raise FetchBlockedError("network_error", "目標網站連線中斷或回應異常。") from err
