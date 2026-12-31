"""Links displayed in Discord. These helpers never fetch a URL."""
from __future__ import annotations

import os
import urllib.parse


_PROJECT_DOCS = "https://github.com/cdopkr114/hk-cycle-timetable-bot/blob/main"


def safe_link_url(raw_url: str, *, max_length: int = 512) -> str:
    """Accept HTTPS links that fit Discord buttons and contain no embedded credentials."""
    s = (raw_url or "").strip()
    if not s or len(s) > max_length or any(ch.isspace() or ord(ch) < 32 for ch in s):
        return ""
    if "://" not in s and "." in s:
        s = "https://" + s
        if len(s) > max_length:
            return ""
    try:
        parsed = urllib.parse.urlsplit(s)
    except ValueError:
        return ""
    if (
        parsed.scheme.lower() == "https"
        and parsed.netloc
        and parsed.username is None
        and parsed.password is None
        and "." in (parsed.hostname or "")
    ):
        return s
    return ""


def policy_url(setting: str, document: str) -> str:
    """Keep operator-supplied URLs inside a single Markdown link."""
    url = safe_link_url(os.getenv(setting) or "")
    if not url or any(c in url for c in "<>\\"):
        return f"{_PROJECT_DOCS}/{document}"
    return url.replace("(", "%28").replace(")", "%29")
