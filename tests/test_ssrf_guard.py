import socket
import unittest
from unittest.mock import patch

from ssrf_guard import (
    SSRFBlockedError,
    detect_blocked_page,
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


if __name__ == "__main__":
    unittest.main()
