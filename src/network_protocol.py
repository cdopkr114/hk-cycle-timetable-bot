"""Opt-in HKTT invite routing. Local six-character codes never enter this protocol."""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from json_import import load_import_json
from ssrf_guard import FetchBlockedError, post_network_json, validate_public_https_url

MAX_BYTES = 600 * 1024
PUBLICATION_TTL = 7 * 86400
CLASS_LEASE = 3 * 3600
CODE = re.compile(r"(HK|CLS|CAL)-[A-Z2-7]{16}", re.ASCII)
KEY = re.compile(r"[a-f0-9]{64}", re.ASCII)
_HOST = r"[a-z0-9.-]{1,253}"
_INVITE = re.compile(rf"({CODE.pattern})(?:@({_HOST}))?", re.ASCII | re.I)


class NetworkError(ValueError):
    """Report only a fixed localized message at the interaction boundary."""


class Unavailable(NetworkError):
    """A transient failure. Only existing subscribers can try a replica."""


class Withdrawn(NetworkError):
    """The authoritative server has revoked an invitation."""


def origin(value: str) -> str:
    if not isinstance(value, str) or "#" in value:
        raise NetworkError("Expected an HTTPS origin")
    parsed = urlsplit(validate_public_https_url(value, resolve_dns=False))
    host = parsed.hostname or ""
    if (not re.fullmatch(_HOST, host) or "." not in host or host.endswith(".")
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise NetworkError("Expected a public HTTPS origin")
    return "https://" + host


def encode(data: Any) -> bytes:
    raw = json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
    if len(raw) > MAX_BYTES:
        raise NetworkError("Too large")
    return raw


def new_code(kind: str) -> str:
    if kind not in ("HK", "CAL", "CLS"):
        raise NetworkError("Unknown invite kind")
    return kind + "-" + base64.b32encode(secrets.token_bytes(10)).decode()


def valid_token(token: str) -> bool:
    return (len(token) >= 32 and token.isascii() and token.isprintable()
            and " " not in token and "," not in token
            and token != os.getenv("DISCORD_BOT_TOKEN", "").strip())


@dataclass(frozen=True)
class Config:
    mode: str = "local"
    hub: str = ""
    public: str = ""
    peers: frozenset[str] = frozenset()
    hub_token: str = field(default="", repr=False)
    publish_token: str = field(default="", repr=False)
    mirror: bool = False
    interval: int = 900

    @classmethod
    def from_env(cls) -> Config:
        mode = os.getenv("HKTT_NETWORK_MODE", "local").strip().lower() or "local"
        if mode == "local":
            return cls()
        if mode not in ("hub", "hybrid", "federation"):
            raise NetworkError("Invalid network mode")
        hub = origin(os.getenv("HKTT_HUB_URL", "")) if mode != "federation" else ""
        public = os.getenv("HKTT_PUBLIC_URL", "").strip() if mode != "hub" else ""
        public = origin(public) if public else ""
        peers = frozenset(origin(s.strip()) for s in os.getenv("HKTT_PEERS", "").split(",") if s.strip())
        if (public and public == hub) or (mode == "hybrid" and not public):
            raise NetworkError("A hybrid instance needs distinct public and hub origins")
        if not (public or hub or peers):
            raise NetworkError("No trusted destination")
        interval = int(os.getenv("HKTT_SYNC_INTERVAL", "900") or 900)
        if not 60 <= interval <= 3600:
            raise NetworkError("Invalid sync interval")
        return cls(mode, hub, public, peers, os.getenv("HKTT_HUB_TOKEN", "").strip(),
                   os.getenv("HKTT_PUBLISH_TOKEN", "").strip(),
                   mode == "hybrid" and os.getenv("HKTT_ALLOW_MIRROR", "").lower() == "true", interval)

    @property
    def primary(self) -> str:
        return self.hub if self.mode == "hub" else self.public

    @property
    def can_publish(self) -> bool:
        return bool(self.mode != "local" and self.primary and (not self.hub or valid_token(self.hub_token))
                    and (not self.public or valid_token(self.publish_token)))

    def trusted(self, target: str) -> bool:
        return bool(target and self.mode != "local" and target in (self.peers | {self.hub, self.public}))

    def writer(self, target: str) -> str:
        if not self.trusted(target) or target not in (self.hub, self.public):
            raise NetworkError("Unconfigured publisher")
        token = self.hub_token if target == self.hub else self.publish_token
        if not valid_token(token):
            raise NetworkError("Missing publishing credential")
        return token


def configured() -> Config:
    """A bad network setting must never take down local timetable commands."""
    try:
        return Config.from_env()
    except ValueError:
        return Config()


def parse_invite(raw: str) -> tuple[str, str] | None:
    """Accept only a complete invite or its exact code. Never follow a pasted URL."""
    lines = raw.strip().splitlines()
    if not lines:
        return None
    if len(lines) != 1 and (len(lines) != 2 or lines[0].strip() != "📅 HKTT NETWORK"):
        return None
    text = lines[-1].strip()
    url = re.fullmatch(r"https://(" + _HOST + r")/join/([A-Za-z0-9-]+)", text, re.I | re.ASCII)
    if url:
        text = url[2] + "@" + url[1]
    match = _INVITE.fullmatch(text)
    if not match:
        return None
    return match[1].upper(), origin("https://" + match[3]) if match[3] else ""


def rpc(config: Config, target: str, op: str, **fields: Any) -> dict[str, Any]:
    if not config.trusted(target):
        raise NetworkError("Untrusted origin")
    token = config.writer(target) if op in ("put", "renew", "revoke") else ""
    wire = encode({"v": 1, "op": op, **fields})
    try:
        raw = post_network_json(target, wire, token=token, max_bytes=MAX_BYTES)
    except (OSError, FetchBlockedError) as err:
        raise Unavailable("Network unavailable") from err
    result = load_import_json(raw.decode("utf-8"))
    if not isinstance(result, dict) or result.get("v") != 1:
        raise NetworkError("Invalid response")
    if result.get("status") == "revoked":
        raise Withdrawn("Revoked")
    if result.get("status") != "ok":
        raise NetworkError("Not available")
    return result
