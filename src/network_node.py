"""Small self-hostable directory, relay or direct publisher. No Discord account needed."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sqlite3
import time
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from aiohttp import web
from dotenv import dotenv_values

from json_import import load_import_json
from network_protocol import (
    CLASS_LEASE, CODE, KEY, MAX_BYTES, PUBLICATION_TTL, NetworkError, encode, origin, valid_token,
)


def _digest(key: str) -> str:
    if not isinstance(key, str) or not KEY.fullmatch(key):
        raise NetworkError("Invalid credential")
    return hashlib.sha256(key.encode()).hexdigest()


class Node:
    """One serialized SQLite writer. The hub never fetches a peer URL."""

    def __init__(self, url: str, token: str, path: str | Path) -> None:
        self.url = origin(url)
        tokens = [s.strip() for s in token.split(",")]
        if any(not valid_token(s) for s in tokens):
            raise NetworkError("Configure a dedicated publishing token")
        self._tokens = [s.encode() for s in tokens]
        self.db = sqlite3.connect(path)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA secure_delete=ON")
        self.db.execute("""CREATE TABLE IF NOT EXISTS shares(
            code TEXT PRIMARY KEY, owner_hash TEXT NOT NULL, revision INTEGER NOT NULL,
            source TEXT NOT NULL, mirror TEXT NOT NULL, reader TEXT NOT NULL,
            payload BLOB, expires INTEGER NOT NULL, revoked INTEGER NOT NULL DEFAULT 0
        )""")
        self.db.execute("CREATE INDEX IF NOT EXISTS shares_expiry ON shares(expires)")
        self.purge()

    def purge(self) -> None:
        with self.db:
            self.db.execute("DELETE FROM shares WHERE expires<=?", (int(time.time()),))

    def close(self) -> None:
        self.db.close()

    def handle(self, request: Any, token: str = "") -> dict[str, Any]:
        now = int(time.time())
        if not isinstance(request, dict) or request.get("v") != 1:
            raise NetworkError("Unsupported protocol")
        op = request.get("op")
        code = request.get("code")
        if not isinstance(code, str) or not CODE.fullmatch(code):
            raise NetworkError("Invalid code")
        ok = {"v": 1, "status": "ok"}
        writing = op in ("put", "renew", "revoke")
        if writing and not any(hmac.compare_digest(token.encode(), key) for key in self._tokens):
            raise NetworkError("Access denied")
        with self.db:
            self.db.execute("DELETE FROM shares WHERE expires <= ?", (now,))
            row = self.db.execute("SELECT * FROM shares WHERE code=?", (code,)).fetchone()
            if writing:
                owner = _digest(request["owner"])
                if row and not hmac.compare_digest(owner, row["owner_hash"]):
                    raise NetworkError("Invalid owner")
                if op == "renew":
                    if not code.startswith("CLS-") or (row and row["revoked"]):
                        raise NetworkError("Not renewable")
                    if row and row["revision"] == request["revision"]:
                        self.db.execute("UPDATE shares SET expires=? WHERE code=?", (now + CLASS_LEASE, code))
                        return ok
                    return {**ok, "upload": True}
                if op == "revoke":
                    # Retain no timetable or read credential in a tombstone.
                    self.db.execute("""INSERT OR REPLACE INTO shares VALUES(?,?,0,'','','',NULL,?,1)""",
                                    (code, owner, now + PUBLICATION_TTL))
                    return ok
                self._put(request, row, owner, now)
                return ok
            if row is None:
                return {"v": 1, "status": "missing"}
            if row["revoked"]:
                return {"v": 1, "status": "revoked"}
            if op == "lookup":
                if row["source"] != self.url:
                    # An alias may identify an origin but cannot enroll a new member.
                    return {**ok, "route": row["source"]}
            elif op == "sync":
                if not code.startswith("CLS-") or not row["payload"] or not hmac.compare_digest(
                    _digest(request["reader"]), _digest(row["reader"])
                ):
                    raise NetworkError("Subscription required")
                if request.get("revision") == row["revision"]:
                    return {**ok, "unchanged": True, "revision": row["revision"]}
            else:
                raise NetworkError("Unsupported operation")
            return {**ok, "code": code, "source": row["source"], "revision": row["revision"],
                    "mirror": row["mirror"], "reader": row["reader"], "data": json.loads(row["payload"])}

    def _put(self, req: dict[str, Any], row: sqlite3.Row | None, owner: str, now: int) -> None:
        code = req["code"]
        rev = req["revision"]
        source = origin(req["source"])
        mirror = origin(req["mirror"]) if req["mirror"] else ""
        remote = self.url != source
        managed = code.startswith("CLS-")
        if type(rev) is not int or not 1 <= rev < 2**63 or (not managed and rev != 1):
            raise NetworkError("Invalid revision")
        if mirror and (not managed or mirror == source or (remote and mirror != self.url)):
            raise NetworkError("Invalid mirror")
        reader = req["reader"]
        if managed and (not remote or mirror):
            _digest(reader)
        elif reader != "":
            raise NetworkError("Unexpected reader")
        data = req["data"]
        if remote and not mirror:
            if data is not None:
                raise NetworkError("Unexpected data on a directory entry")
            payload = None
        else:
            if not isinstance(data, dict) or set(data) != {"school", "template", "class_calibration", "schema_version"}:
                raise NetworkError("Invalid publication")
            payload = encode(data)
            if len(payload) > 512 * 1024:
                raise NetworkError("Pack too large")
        expires = now + (CLASS_LEASE if managed else PUBLICATION_TTL)
        if row:
            if (row["revoked"] or rev < row["revision"] or source != row["source"]
                    or mirror != row["mirror"] or reader != row["reader"]
                    or (rev == row["revision"] and payload != row["payload"])):
                raise NetworkError("Publication changed")
            if not managed:
                expires = row["expires"]
        self.db.execute("INSERT OR REPLACE INTO shares VALUES(?,?,?,?,?,?,?,?,0)",
                        (code, owner, rev, source, mirror, reader, payload, expires))


def create_app(node: Node) -> web.Application:
    # Bind only to loopback. Apply per-client rate limits at the HTTPS reverse proxy.
    app = web.Application(client_max_size=MAX_BYTES)
    budget = 100.0
    last = time.monotonic()

    async def api(request: web.Request) -> web.Response:
        nonlocal budget, last
        now = time.monotonic()
        budget = min(100.0, budget + 25 * (now - last))
        last = now
        if budget < 1:
            raise web.HTTPTooManyRequests()
        budget -= 1
        if request.content_type != "application/json" or request.headers.get("Content-Encoding"):
            raise web.HTTPUnsupportedMediaType()
        try:
            body = load_import_json((await request.read()).decode("utf-8"))
            auth = request.headers.get("Authorization", "")
            result = node.handle(body, auth[7:] if auth.startswith("Bearer ") else "")
            raw = encode(result)
        except (ValueError, KeyError, TypeError, OverflowError):
            raise web.HTTPBadRequest(text="Invalid request") from None
        return web.Response(body=raw, content_type="application/json", headers={"Cache-Control": "no-store"})

    async def expire() -> None:
        while True:
            await asyncio.sleep(300)
            node.purge()

    async def cleanup(_: web.Application) -> AsyncIterator[None]:
        task = asyncio.create_task(expire())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            node.close()

    app.router.add_post("/v1/hktt", api)
    app.cleanup_ctx.append(cleanup)
    return app


if __name__ == "__main__":
    os.umask(0o077)
    root = Path(__file__).resolve().parents[1]
    settings = {**dotenv_values(root / ".env.node"), **os.environ}
    path = Path(settings.get("HKTT_NODE_DB") or root / "data" / "network.db")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    instance = Node(settings.get("HKTT_NODE_URL") or "", settings.get("HKTT_NODE_TOKEN") or "", path)
    web.run_app(create_app(instance), host="127.0.0.1",
                port=int(settings.get("HKTT_NODE_PORT") or "8765"), access_log=None)
