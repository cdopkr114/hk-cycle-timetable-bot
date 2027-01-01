"""Publisher-side state. Commit a version before sending, never hold SQLite during HTTP."""
from __future__ import annotations

import hmac
import secrets
import time
from dataclasses import dataclass
from typing import Any

from db import TimetableDB
from network_packs import fingerprint, make_pack
from network_protocol import PUBLICATION_TTL, Config, NetworkError, Unavailable, new_code, rpc


@dataclass(frozen=True)
class Invitation:
    code: str
    source: str
    registered: bool
    expires: int

    @property
    def text(self) -> str:
        return f"📅 HKTT NETWORK\n{self.code}@{self.source.removeprefix('https://')}"


def invitations(db: TimetableDB, uid: str) -> dict[str, Invitation]:
    with db.transaction() as cur:
        rows = cur.execute("""SELECT kind,code,source,registered,expires FROM network_exports
            WHERE uid=? AND cancelled=0 AND (expires=0 OR expires>?)""", (uid, int(time.time())))
        return {r["kind"]: Invitation(r["code"], r["source"], bool(r["registered"]), r["expires"])
                for r in rows}


def _cancel(db: TimetableDB, uid: str, code: str) -> None:
    with db.transaction() as cur:
        cur.execute("""UPDATE network_exports SET cancelled=1, uid='', reader='', fingerprint='', class_id=NULL
                       WHERE uid=? AND code=? AND cancelled=0""", (uid, code))
        if not cur.rowcount:
            raise NetworkError("Publication changed")


def _owner(row: dict[str, Any], target: str) -> str:
    # Each destination has a separate write capability, even for the same invitation.
    return hmac.digest(bytes.fromhex(row["owner"]), target.encode(), "sha256").hex()


def revoke(db: TimetableDB, config: Config, uid: str, code: str) -> bool:
    _cancel(db, uid, code)
    return _withdraw(db, config, code)


def _withdraw(db: TimetableDB, config: Config, code: str) -> bool:
    with db.transaction() as cur:
        found = cur.execute("SELECT * FROM network_exports WHERE code=? AND cancelled=1", (code,)).fetchone()
        if not found:
            return True
        row = dict(found)
    done = True
    for target in (row["source"], row["hub"]):
        if not target:
            continue
        try:
            rpc(config, target, "revoke", code=code, owner=_owner(row, target))
        except ValueError:
            done = False
    if done:
        with db.transaction() as cur:
            cur.execute("DELETE FROM network_exports WHERE code=? AND cancelled=1", (code,))
    return done


def _send(config: Config, row: dict[str, Any], data: dict[str, Any] | None,
          target: str, *, renew: bool) -> None:
    code, revision = row["code"], row["revision"]
    owner = _owner(row, target)
    if renew and not rpc(config, target, "renew", code=code, owner=owner, revision=revision).get("upload"):
        return
    include = target == row["source"] or target == row["mirror"]
    rpc(config, target, "put", owner=owner, code=code, revision=revision,
        source=row["source"], mirror=row["mirror"], reader=row["reader"] if include else "",
        data=data if include else None)


def _deliver(db: TimetableDB, config: Config, row: dict[str, Any],
             data: dict[str, Any] | None, *, renew: bool = False) -> bool:
    # A directory outage must not prevent a direct publication or renewal.
    primary_ok = True
    if data is not None:
        try:
            _send(config, row, data, row["source"], renew=renew)
        except Unavailable:
            # Only an already published, explicitly mirrored class can keep
            # serving existing readers during an outage at the source.
            if not renew or not row["mirror"]:
                raise
            primary_ok = False
    if not row["hub"]:
        return True
    try:
        _send(config, row, data, row["hub"], renew=renew)
        registered = True
    except ValueError:
        registered = False
    with db.transaction() as cur:
        cur.execute("UPDATE network_exports SET registered=? WHERE code=? AND revision=?",
                    (int(registered), row["code"], row["revision"]))
    return primary_ok and registered


def publish(db: TimetableDB, config: Config, uid: str, kind: str, expected_digest: str,
            *, mirror: bool = False) -> Invitation:
    if not config.can_publish or (mirror and (not config.mirror or kind != "CLS")):
        raise NetworkError("Publishing disabled")
    code = new_code(kind)
    now = int(time.time())
    with db.transaction() as cur:
        data, cid = make_pack(db, uid, kind)
        if fingerprint(data) != expected_digest:
            raise NetworkError("Preview changed")
        cur.execute("DELETE FROM network_exports WHERE expires>0 AND expires<=?", (now,))
        if kind in invitations(db, uid):
            raise NetworkError("Already published")
        hub = config.hub if config.mode == "hybrid" else ""
        cur.execute("""INSERT INTO network_exports
            (code,uid,kind,class_id,source,hub,mirror,owner,reader,revision,fingerprint,expires)
            VALUES(?,?,?,?,?,?,?,?,?,1,?,?)""",
            (code, uid, kind, cid, config.primary, hub, hub if mirror else "", secrets.token_hex(32),
             secrets.token_hex(32) if cid else "", expected_digest, 0 if cid else now + PUBLICATION_TTL))
        row = dict(cur.execute("SELECT * FROM network_exports WHERE code=?", (code,)).fetchone())
    try:
        _deliver(db, config, row, data)
    except ValueError:
        revoke(db, config, uid, code)
        raise
    result = invitations(db, uid).get(kind)
    if not result or result.code != code:
        raise NetworkError("Publication withdrawn")
    return result


def publication_codes(db: TimetableDB) -> list[str]:
    with db.transaction() as cur:
        cur.execute("DELETE FROM network_exports WHERE expires>0 AND expires<=?", (int(time.time()),))
        return [r[0] for r in cur.execute("""SELECT code FROM network_exports
            WHERE cancelled OR class_id IS NOT NULL OR (hub!='' AND NOT registered)
            ORDER BY cancelled DESC""")]


def refresh_publication(db: TimetableDB, config: Config, code: str) -> bool:
    data = None
    with db.transaction() as cur:
        found = cur.execute("SELECT * FROM network_exports WHERE code=?", (code,)).fetchone()
        if not found:
            return True
        row = dict(found)
        if not row["cancelled"]:
            if (row["source"] != config.primary or (row["hub"] and row["hub"] != config.hub)
                    or (row["mirror"] and not config.mirror)):
                _cancel(db, row["uid"], code)
                row["cancelled"] = True
            elif row["class_id"]:
                data, cid = make_pack(db, row["uid"], "CLS")
                if cid != row["class_id"]:
                    raise NetworkError("Class changed")
                digest = fingerprint(data)
                if digest != row["fingerprint"]:
                    row["revision"] += 1
                    cur.execute("UPDATE network_exports SET revision=?,fingerprint=? WHERE code=?",
                                (row["revision"], digest, code))
    if row["cancelled"]:
        return _withdraw(db, config, code)
    return _deliver(db, config, row, data, renew=bool(row["class_id"]))
