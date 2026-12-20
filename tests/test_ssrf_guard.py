import socket
import unittest
from unittest.mock import patch

from ssrf_guard import (
    SSRFBlockedError,
    _PinnedHTTPSConnection,
    detect_blocked_page,
    safe_fetch_text,
    validate_public_https_url,
)


class TestSSRFGuard(unittest.TestCase):
    def test_blocks_non_https_and_bad_ports_and_creds(self) -> None:
        bad_urls = [
            "",
            "http://example.edu.hk/cal",
            "ftp://example.edu.hk/cal.ics",
            "file:///etc/passwd",
            "https://user:pass@example.edu.hk/cal",
            "https://example.edu.hk:8443/cal",
            "https://example.edu.hk:8080/cal",
            "https://localhost/cal",
            "https://intranet.local/cal",
            "https://service.internal/cal",
            "https://example.edu.hk/\ncal",
        ]
        for url in bad_urls:
            with self.subTest(url=url):
                with self.assertRaises(SSRFBlockedError):
                    validate_public_https_url(url, resolve_dns=False)

    def test_blocks_private_loopback_link_local_cgnat_and_ipv6_mapped(self) -> None:
        bad_ips = [
            "https://127.0.0.1/cal",
            "https://10.0.0.1/cal",
            "https://172.16.5.4/cal",
            "https://192.168.1.10/cal",
            "https://169.254.169.254/latest/meta-data/",
            "https://100.64.0.1/cal",
            "https://[::1]/cal",
            "https://[::ffff:127.0.0.1]/cal",
            "https://[::ffff:169.254.169.254]/cal",
        ]
        for url in bad_ips:
            with self.subTest(url=url):
                with self.assertRaises(SSRFBlockedError):
                    validate_public_https_url(url, resolve_dns=True)

    def test_blocks_dns_resolving_to_private_ip(self) -> None:
        fake_addrinfo = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.20.30.40", 443)),
        ]
        with patch("ssrf_guard.socket.getaddrinfo", return_value=fake_addrinfo):
            with self.assertRaises(SSRFBlockedError):
                validate_public_https_url("https://rebind.example.edu.hk/cal", resolve_dns=True)

    def test_allows_dns_resolving_to_public_ip(self) -> None:
        fake_addrinfo = [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443)),
        ]
        with patch("ssrf_guard.socket.getaddrinfo", return_value=fake_addrinfo):
            res = validate_public_https_url("https://www.example.edu.hk/calendar/", resolve_dns=True)
            self.assertEqual(res, "https://www.example.edu.hk/calendar/")

    def test_detect_cloudflare_and_login_wall(self) -> None:
        self.assertEqual(
            detect_blocked_page("<html><title>Just a moment...</title></html>", status=403, headers={"cf-ray": "abc"}),
            "cloudflare",
        )
        self.assertEqual(
            detect_blocked_page("<html><body>eClass Intranet Login</body></html>", status=200),
            "login_wall",
        )
        self.assertIsNone(
            detect_blocked_page("<html><iframe src='https://calendar.google.com/calendar/embed?src=abc'></iframe></html>", status=200)
        )

    def test_public_school_page_with_eclass_navbar_not_flagged_as_login_wall(self) -> None:
        public_html = (
            "<html><head><title>Example Secondary School - School Calendar</title></head>"
            "<body><nav><a href='https://eclass.example.edu.hk'>eClass 學生登入</a></nav>"
            + ("<p>School news and calendar content.</p>" * 200)
            + "</body></html>"
        )
        self.assertIsNone(detect_blocked_page(public_html, status=200))

        real_eclass_login = (
            "<html><head><title>eClass Integrated Platform</title></head>"
            "<body><form><input name='user'><input type='password' name='pw'></form></body></html>"
        )
        self.assertEqual(detect_blocked_page(real_eclass_login, status=200), "login_wall")

    def test_dns_rebinding_toctou_blocked_on_pinned_connect(self) -> None:
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        rebind_loopback = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
        with patch("ssrf_guard.socket.getaddrinfo", side_effect=[public_info, rebind_loopback]), \
             patch("ssrf_guard.socket.socket") as mock_sock_cls:
            with self.assertRaises(SSRFBlockedError):
                safe_fetch_text("https://rebind.example.edu.hk/calendar.ics")
            mock_sock_cls.assert_not_called()

    def test_pinned_https_connection_connects_verified_ip_with_sni_hostname(self) -> None:
        public_info = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]
        with patch("ssrf_guard.socket.getaddrinfo", return_value=public_info), \
             patch("ssrf_guard.socket.socket") as mock_sock_cls:
            fake_raw_sock = mock_sock_cls.return_value
            conn = _PinnedHTTPSConnection("www.example.edu.hk", 443, timeout=5)
            with patch.object(conn._context, "wrap_socket", return_value="wrapped_tls_sock") as mock_wrap:
                conn.connect()
                fake_raw_sock.connect.assert_called_once_with(("93.184.216.34", 443))
                mock_wrap.assert_called_once_with(fake_raw_sock, server_hostname="www.example.edu.hk")
                self.assertEqual(conn.sock, "wrapped_tls_sock")

    def test_wave7_wave8_ssrf_and_decompression_guards(self) -> None:
        import gzip
        from ssrf_guard import FetchBlockedError, _decompress_bounded

        adv_urls = [
            "https://@example.edu.hk/cal.ics",
            "https://example.edu.hk\\@127.0.0.1/cal.ics",
            "https://127.1/cal.ics",
            "https://0x7f000001/cal.ics",
            "https://2130706433/cal.ics",
            "https://[fec0::1]/cal.ics",
            "https://192.88.99.1/cal.ics",
            "https://[2001:20::1]/cal.ics",
            "https://[3fff::1]/cal.ics",
            "https://evil.localhost/cal.ics",
            "https://foo.localhost.localdomain/cal.ics",
        ]
        for url in adv_urls:
            with self.subTest(url=url):
                with self.assertRaises(SSRFBlockedError):
                    validate_public_https_url(url, resolve_dns=False)

        # Unknown Content-Encoding rejected; gzip bomb bounded by max_bytes
        with self.assertRaises(FetchBlockedError):
            _decompress_bounded(b"abc", "br", max_bytes=1024)
        bomb = gzip.compress(b"A" * 5000)
        with self.assertRaises(FetchBlockedError):
            _decompress_bounded(bomb, "gzip", max_bytes=1024)
        small_gz = gzip.compress(b"BEGIN:VCALENDAR")
        self.assertEqual(_decompress_bounded(small_gz, "gzip", max_bytes=1024), b"BEGIN:VCALENDAR")

        # HTTP 200 public page mentioning challenge-platform is NOT misclassified as Cloudflare
        self.assertIsNone(
            detect_blocked_page("<html><body><script src='challenge-platform'></script><a href='basic.ics'>cal</a></body></html>", status=200)
        )

    def test_wave9_cf_ics_bypass_js_exemption_and_multimember_gzip(self) -> None:
        import gzip
        from ssrf_guard import _decompress_bounded, _read_bounded_with_deadline, FetchBlockedError
        import time

        # 1. Cloudflare 403/503 with .ics substring is STILL flagged as cloudflare
        self.assertEqual(
            detect_blocked_page(
                "<html><title>Just a moment...</title><body>fetching basic.ics</body></html>",
                status=403,
            ),
            "cloudflare",
        )
        # 2. Password login form containing .ics in query param is flagged as login_wall
        self.assertEqual(
            detect_blocked_page(
                "<html><title>eClass Login</title><form action='?next=cal.ics'><input type='password'></form></html>",
                status=200,
            ),
            "login_wall",
        )
        # 3. Small JS file mentioning eclass is NOT flagged as login_wall
        self.assertIsNone(
            detect_blocked_page(
                "const url = 'eclass/menu.js';",
                status=200,
                headers={"Content-Type": "application/javascript; charset=utf-8"},
            )
        )
        # 4. Multi-member RFC 1952 gzip stream decompresses completely
        mm_gz = gzip.compress(b"BEGIN:VCALENDAR\n") + gzip.compress(b"END:VCALENDAR\n")
        self.assertEqual(_decompress_bounded(mm_gz, "gzip", max_bytes=1024), b"BEGIN:VCALENDAR\nEND:VCALENDAR\n")

        # 5. _read_bounded_with_deadline uses read1() and enforces global deadline
        class _SlowStream:
            def __init__(self) -> None:
                self.read1_calls = 0

            def read1(self, n: int) -> bytes:
                self.read1_calls += 1
                return b"A"

            def read(self, n: int) -> bytes:
                raise AssertionError("should prefer read1()")

        ss = _SlowStream()
        with self.assertRaises(FetchBlockedError):
            _read_bounded_with_deadline(ss, 1024, time.monotonic() - 1.0, raise_on_limit=True)


if __name__ == "__main__":
    unittest.main()
