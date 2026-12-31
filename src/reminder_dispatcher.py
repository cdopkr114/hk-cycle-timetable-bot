"""Build and send due cards with final revision checks and cancellation-safe receipts."""
from __future__ import annotations

import asyncio
import sys
import time
import discord
from datetime import datetime
from typing import Any
from db import TimetableDB
from models import UserProfile, SchedulePayload
from i18n import normalize_lang, tr
from ops_metrics import record_metrics
from profile_guard import calendar_revision
from notification_service import DeliverySlot, delivery_decision, record_unsent_dm
from schedule_engine import get_tz
from ui_embeds import static_dm_card, build_timetable_embed
from dataclasses import dataclass
from collections.abc import Callable


@dataclass(frozen=True)
class ReminderDispatcher:
    client: discord.Client
    db: TimetableDB
    stopping: Callable[[], bool]
    clock: Callable[[], datetime]
    build: Callable[..., tuple[SchedulePayload, dict[str, Any] | None]]

    def _delivery_state(self, uid: str) -> tuple[UserProfile | None, bytes]:
        # Keep the transaction short. Neither refreshing a feed nor sending a
        # Discord message may hold a database lock.
        with self.db.transaction():
            user = self.db.get_user(uid)
            return user, calendar_revision(self.db, user["school_key"]) if user else b""

    def _record_unsent_dm(self, profile: UserProfile, target_date: str, *, disable: bool,
                          expected_calendar: bytes | None = None) -> bool:
        return record_unsent_dm(self.db, profile, target_date, disable=disable,
                                expected_calendar=expected_calendar)

    async def dispatch(self, now_dt: datetime | None) -> dict[str, int]:
        started = time.perf_counter()
        max_lag_minutes = 0
        current = now_dt or self.clock()
        if current.tzinfo is not None:
            current = current.astimezone(get_tz())
        local_date_iso = current.date().isoformat()
        current_hm = current.strftime("%H:%M")
        due_users = await asyncio.to_thread(
            self.db.list_due_dm_push_users, local_date_iso, current_hm, lightweight=True,
        )

        stats = {"sent": 0, "skipped": 0, "forbidden_disabled": 0, "errors": 0}
        for u in due_users:
            if self.stopping() or self.client.is_closed():
                break
            uid = str(u["discord_user_id"])
            target_date = str(u.get("_push_target_date") or local_date_iso)
            slot = DeliverySlot(u["dm_push_time"], target_date)
            hour, minute = map(int, slot.time.split(":"))
            lag = current.hour * 60 + current.minute - hour * 60 - minute
            max_lag_minutes = max(max_lag_minutes, lag % 1440)

            fresh = None
            try:
                fresh, revision = await asyncio.to_thread(self._delivery_state, uid)
                if not fresh or not slot.still_due(fresh):
                    stats["skipped"] += 1
                    continue
                if not fresh.get("managed_class_id") and not any((fresh.get("cycle_days") or {}).values()):
                    await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=False,
                                            expected_calendar=revision)
                    stats["skipped"] += 1
                    continue

                # The receipt belongs to the original slot, but after midnight
                # the recipient sees today's date and today's classes.
                late = target_date != local_date_iso

                async def build_card() -> tuple[SchedulePayload, dict[str, Any] | None]:
                    return await asyncio.to_thread(
                        self.build, self.db, uid,
                        mode="today" if late else "tomorrow", now_dt=current, track_metrics=False,
                    )

                payload, runtime_cfg = await build_card()
                post_sync, latest_revision = await asyncio.to_thread(self._delivery_state, uid)
                # Lazy class sync, subscription refresh and in-place calendar edits
                # can all change the source while the card is being built.
                if post_sync is not None and (
                    slot.class_advanced(fresh, post_sync)
                    or (post_sync == fresh and revision != latest_revision)
                ):
                    fresh, revision = post_sync, latest_revision
                    payload, runtime_cfg = await build_card()
                decision = delivery_decision(payload, fresh)
                if decision == "retry":
                    stats["skipped"] += 1
                    continue
                if decision == "skip":
                    await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=False,
                                            expected_calendar=revision)
                    stats["skipped"] += 1
                    continue

                try:
                    uid_int = int(uid)
                except ValueError:
                    disabled = await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=True)
                    stats["forbidden_disabled" if disabled else "skipped"] += 1
                    continue
                discord_user = self.client.get_user(uid_int)
                if discord_user is None:
                    discord_user = await self.client.fetch_user(uid_int)
                # Both the calendar refresh and Discord lookup may take several
                # seconds. Respect opt-outs, deletions and edits during that time.
                latest, latest_revision = await asyncio.to_thread(self._delivery_state, uid)
                if (self.stopping() or self.client.is_closed() or not slot.still_due(latest)
                        or latest != fresh or latest_revision != revision):
                    stats["skipped"] += 1
                    continue
                if now_dt is None and self.clock().date() != current.date():
                    # A slow lookup crossed midnight. Rebuild on the next tick.
                    stats["skipped"] += 1
                    break
                card: dict[str, Any] = dict(payload)
                embed = build_timetable_embed(card, runtime_cfg)
                user_lang = normalize_lang((runtime_cfg or {}).get("language") or fresh.get("language"))
                info = card.get("info") or {}
                embed = static_dm_card(embed, card, user_lang)
                await discord_user.send(
                    content=tr(user_lang, "🌙 **上課提醒：尚缺課表資料**", "🌙 **School reminder: lessons missing**")
                    if info.get("cycle_day") and not info.get("lessons") else tr(
                        user_lang,
                        "🌙 **每晚課表小提醒：今天的課表來啦！**" if late else "🌙 **每晚課表小提醒：明天的課表來啦！**",
                        "🌙 **Nightly Timetable Reminder: Today's classes are ready!**" if late
                        else "🌙 **Nightly Timetable Reminder: Tomorrow's classes are ready!**",
                    ),
                    embed=embed,
                )
                # Once Discord accepted the message, finish the receipt before
                # releasing the batch lock or allowing shutdown to close SQLite.
                receipt = asyncio.create_task(asyncio.to_thread(self.db.record_dm_delivery, fresh, target_date))
                try:
                    await asyncio.shield(receipt)
                except asyncio.CancelledError:
                    try:
                        await receipt
                    except Exception as err:
                        # Keep shutdown cancellation even if SQLite failed too.
                        print(f"⚠️ Nightly DM receipt warning: {type(err).__name__}", file=sys.stderr)
                    raise
                stats["sent"] += 1
            except (discord.Forbidden, discord.NotFound):
                try:
                    disabled = fresh is not None and await asyncio.to_thread(self._record_unsent_dm, fresh, target_date, disable=True)
                    stats["forbidden_disabled" if disabled else "skipped"] += 1
                except Exception as err:
                    print(f"⚠️ Nightly DM disable warning: {type(err).__name__}", file=sys.stderr)
                    stats["errors"] += 1
            except Exception as err:
                print(f"⚠️ Nightly DM push warning: {type(err).__name__}", file=sys.stderr)
                stats["errors"] += 1
        if due_users:
            record_metrics("dm_batch", started, due=len(due_users), max_initial_lag_minutes=max_lag_minutes, **stats)
        return stats
