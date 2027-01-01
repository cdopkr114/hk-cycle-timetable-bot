"""Resolve cross-instance invitations, confirm imports and refresh class subscriptions."""
from __future__ import annotations

import secrets
from dataclasses import dataclass, field
from typing import Any, Callable

from class_members import sync_all_class_members, sync_member_to_class
from class_pack import _PreparedPack
from class_sync_service import join_managed_class
from db import TimetableDB
from network_packs import fingerprint, make_pack, save_school, validate_pack
from network_protocol import KEY, Config, NetworkError, Unavailable, Withdrawn, origin, parse_invite, rpc
from network_publish import publication_codes, refresh_publication
from profile_guard import current_profile
from timetable_service import apply_template_to_user


@dataclass(frozen=True)
class Offer:
    """Keep only the preview and its identity in a pending Discord button."""
    source: str
    code: str
    revision: int
    mirror: str
    reader: str = field(repr=False)
    digest: str
    school: str
    class_name: str

    @property
    def kind(self) -> str:
        return self.code.split("-")[0]


def _decode(result: dict[str, Any], source: str, code: str) -> tuple[Offer, _PreparedPack]:
    kind = code.split("-")[0]
    reader, mirror = result.get("reader"), result.get("mirror")
    rev = result.get("revision")
    if (result.get("code") != code or result.get("source") != source
            or type(rev) is not int or not 1 <= rev < 2**63
            or not isinstance(reader, str) or not isinstance(mirror, str)):
        raise NetworkError("Wrong publication")
    if kind == "CLS":
        if not KEY.fullmatch(reader) or (mirror and (mirror == source or origin(mirror) != mirror)):
            raise NetworkError("Invalid subscription")
    elif reader or mirror or rev != 1:
        raise NetworkError("Invalid snapshot")
    data = result.get("data")
    if not isinstance(data, dict):
        raise NetworkError("Missing data")
    pack = validate_pack(kind, data)
    return Offer(source, code, rev, mirror, reader, fingerprint(data),
                 pack.school.get("name", ""), pack.template.get("class_name", "")), pack


def lookup(config: Config, raw: str) -> Offer:
    parsed = parse_invite(raw)
    if not parsed:
        raise NetworkError("Invalid network invite")
    code, target = parsed
    target = target or config.hub
    result = rpc(config, target, "lookup", code=code)
    if "route" in result:
        route = result["route"]
        if target != config.hub or not isinstance(route, str) or route == target:
            raise NetworkError("Unexpected route")
        target = route
        result = rpc(config, target, "lookup", code=code)
    return _decode(result, target, code)[0]


def _replica(db: TimetableDB, offer: Offer, pack: _PreparedPack, *, joining: bool) -> dict[str, Any]:
    """One local managed class per remote invite, regardless of student count."""
    with db.transaction() as cur:
        row = cur.execute("SELECT * FROM network_imports WHERE source=? AND code=?",
                          (offer.source, offer.code)).fetchone()
        cls = db.get_managed_class(row["class_id"]) if row else None
        if row:
            if (not cls or row["reader"] != offer.reader or row["mirror"] != offer.mirror
                    or row["revision"] > offer.revision):
                raise NetworkError("Subscription changed")
            if row["revision"] == offer.revision:
                if offer.digest != row["fingerprint"]:
                    raise NetworkError("Version changed")
                return cls
        elif not joining:
            raise NetworkError("Subscription ended")
        values: dict[str, Any] = {
            "school_key": save_school(db, pack, cls["school_key"] if cls else None),
            "school_name": offer.school, "class_name": offer.class_name,
            "homeroom": pack.template.get("homeroom", ""), "template": pack.template,
            "class_calibration": pack.calibration,
        }
        if not cls:
            # This identifier can never be a Discord snowflake.
            cls = db.create_managed_class("remote:" + secrets.token_hex(16), **values)
            cur.execute("""INSERT INTO network_imports
                (source,code,reader,mirror,revision,fingerprint,class_id) VALUES(?,?,?,?,?,?,?)""",
                (offer.source, offer.code, offer.reader, offer.mirror, offer.revision,
                 offer.digest, cls["class_id"]))
            return cls
        updated = db.update_managed_class(cls["class_id"], cls["manager_user_id"], **values)
        if not updated:
            raise NetworkError("Missing class")
        sync_all_class_members(db, cls["class_id"])
        cur.execute("UPDATE network_imports SET revision=?,fingerprint=? WHERE class_id=?",
                    (offer.revision, offer.digest, cls["class_id"]))
        return updated


def accept(db: TimetableDB, config: Config, uid: str, revision: bytes, preview: Offer, lang: str) -> None:
    # Re-check the exact source. A changed directory entry cannot divert confirmation.
    result = rpc(config, preview.source, "lookup", code=preview.code)
    offer, pack = _decode(result, preview.source, preview.code)
    if offer != preview:
        raise NetworkError("Reopen the invitation")
    with current_profile(db, uid, revision), db.transaction() as cur:
        if offer.kind == "CLS":
            local = cur.execute("""SELECT class_id,uid,cancelled FROM network_exports
                WHERE code=? AND source=?""", (offer.code, offer.source)).fetchone()
            if local:
                if local["cancelled"]:
                    raise Withdrawn("Withdrawal pending")
                cls = db.get_managed_class(local["class_id"])
                if (not cls or fingerprint(make_pack(db, local["uid"], "CLS")[0]) != offer.digest
                        or not join_managed_class(db, uid, cls["join_code"], default_language=lang)):
                    raise NetworkError("Local publication changed")
                return
            if db.list_managed_classes_by_manager(uid):
                raise NetworkError("Already a manager")
            cls = _replica(db, offer, pack, joining=True)
            if not sync_member_to_class(db, uid, cls, bump_join_count=True, default_language=lang):
                raise NetworkError("Unable to join")
        elif offer.kind == "HK":
            apply_template_to_user(db, uid, pack.template, school_key=save_school(db, pack),
                                   default_language=lang)
        else:
            db.leave_managed_class(uid)
            db.upsert_user(uid, school_key=save_school(db, pack), clear_calibration=True,
                           language=None if db.get_user(uid) else lang)


def _detach(db: TimetableDB, cid: str) -> None:
    cls = db.get_managed_class(cid)
    if cls:
        db.disband_managed_class(cid, cls["manager_user_id"])


def subscribed(db: TimetableDB, cid: str) -> bool:
    with db.transaction() as cur:
        return bool(cur.execute("SELECT 1 FROM network_imports WHERE class_id=?", (cid,)).fetchone())


def refresh_subscription(db: TimetableDB, config: Config, cid: str) -> str:
    with db.transaction() as cur:
        row = cur.execute("SELECT * FROM network_imports WHERE class_id=?", (cid,)).fetchone()
        if not row:
            return "gone"
        if not db.count_managed_class_members(cid):
            _detach(db, cid)
            return "gone"
    source, code = row["source"], row["code"]

    def fetch(target: str) -> dict[str, Any]:
        return rpc(config, target, "sync", code=code, reader=row["reader"], revision=row["revision"])

    status = "source"
    try:
        result = fetch(source)
    except Withdrawn:
        with db.transaction() as cur:
            if cur.execute("SELECT 1 FROM network_imports WHERE class_id=? AND code=? AND source=?",
                           (cid, code, source)).fetchone():
                _detach(db, cid)
        return "withdrawn"
    except Unavailable:
        if not row["mirror"] or row["mirror"] != config.hub:
            raise
        # A mirror may supply an update to an existing subscriber only. It
        # cannot issue a new invitation, redirect readers or disband the class.
        result = fetch(row["mirror"])
        status = "mirror"
    if result.get("unchanged") and result.get("revision") == row["revision"]:
        return status
    offer, pack = _decode(result, source, code)
    with db.transaction():
        if subscribed(db, cid) and db.count_managed_class_members(cid):
            _replica(db, offer, pack, joining=False)
    return status


def maintenance(db: TimetableDB, config: Config, stopping: Callable[[], bool] = lambda: False) -> int:
    """One serial pass, including retry of queued withdrawals. Return failure count only."""
    if config.mode == "local":
        return 0
    failed = 0
    for code in publication_codes(db):
        if stopping():
            return failed
        try:
            if not refresh_publication(db, config, code):
                failed += 1
        except ValueError:
            failed += 1
    with db.transaction() as cur:
        ids = [r[0] for r in cur.execute("SELECT class_id FROM network_imports")]
    for cid in ids:
        if stopping():
            break
        try:
            refresh_subscription(db, config, cid)
        except ValueError:
            failed += 1
    return failed
