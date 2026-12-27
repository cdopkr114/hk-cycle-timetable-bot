"""Calendar settings, live website discovery and refresh."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
from typing import Any

import discord

from _ui_calendar_forms import OfflineCalendarModal, OddEvenCalendarModal, WeeklyCalendarModal
from _ui_calendar_library import CalendarLibraryView
from _ui_calibration import CalibrationView, EditOfflineEventsModal
from db import CooldownManager, TimetableDB
from i18n import normalize_lang, to_zh_hans, tr
from ssrf_guard import FetchBlockedError, SSRFBlockedError
from ui_setup_common import (
    _finish_deferred_response,
    _OwnerScopedSubMenu,
    _ProfileChangeModal,
    StaleProfileError,
    current_profile,
    _dashboard_for_user,
    _user_lang,
    error_location,
    handle_ui_error,
)


_LOGGER = logging.getLogger("ui_setup")


class WebsiteIcsModal(_ProfileChangeModal):
    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        lang = _user_lang(db, user_id)
        super().__init__(
            db=db, user_id=user_id,
            title=tr(lang, "🌐 自動探測學校官網校曆 (.ics)", "🌐 Auto-Detect School Calendar (.ics)")[:45]
        )
        self.cooldowns = cooldowns
        self.lang = lang

        self.url_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：yourschool.edu.hk 或 https://www.yourschool.edu.hk/calendar",
                "e.g. yourschool.edu.hk or https://www.yourschool.edu.hk/calendar",
            ),
            required=True,
            max_length=500,
        )
        self.school_name_input = discord.ui.TextInput(
            placeholder=tr(
                lang,
                "例如：ABCSS（留空自動從網頁讀取）",
                "e.g. ABCSS (leave blank to auto-detect)",
            ),
            required=False,
            max_length=40,
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校官網網址或公開 .ics（可省略 https://）", "School Website URL or Public .ics Feed")[:45],
                component=self.url_input,
            )
        )
        self.add_item(
            discord.ui.Label(
                text=tr(lang, "學校簡稱（選填，顯示在卡片頂部）", "School Short Name (Optional)")[:45],
                component=self.school_name_input,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_discover", 15.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(
                    lang,
                    f"⏳ 請稍候 `{wait_s}` 秒後再探測網址（保護學校官網流量）。",
                    f"⏳ Please wait `{wait_s}`s before probing again.",
                ),
                ephemeral=True,
            )
            return

        await interaction.response.defer()
        raw_url = self.url_input.value.strip()
        custom_name = self.school_name_input.value.strip()
        try:
            info = await asyncio.to_thread(self.setup.discover, raw_url)
        except (SSRFBlockedError, FetchBlockedError, ValueError) as err:
            err_txt = str(err)
            if err_txt.startswith("已找到貴校官網的 PDF 校曆"):
                header = tr(lang, "📄 **已找到貴校官網的 PDF 校曆**", "📄 **Found School PDF Calendar**")
            elif err_txt.startswith("已找到貴校校曆網頁"):
                header = tr(lang, "🌐 **已找到貴校校曆網頁（非 `.ics` 訂閱源）**", "🌐 **Found Calendar Webpage (Not an `.ics` feed)**")
            elif err_txt.startswith("已成功讀取"):
                header = tr(lang, "ℹ️ **已連線貴校日曆，但未能自動辨識循環周**", "ℹ️ **Connected to calendar, but no cycle days detected**")
            else:
                header = tr(lang, "⚠️ **未能自動綁定該校曆源**", "⚠️ **Could not auto-bind this calendar source**")
            disp_err = to_zh_hans(err_txt) if lang == "zh-Hans" else err_txt
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"{header}：\n{disp_err}\n\n👇 可點下方 **「📆 離線循環」**、**「🏫 小學固定週」**、**「🗓️ 單雙周」** 或 **「🏫 校曆庫」** 繼續設定：",
                    f"{header}:\n{disp_err}\n\n👇 Tap **`📆 Cycle Day`**, **`🏫 Weekly`**, **`🗓️ Odd/Even`**, or **`🏫 Cal Lib`** below to continue:",
                ),
                embed=None,
                view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return
        except Exception as err:
            err_id = f"ERR-{secrets.token_hex(2).upper()}"
            _LOGGER.error("[%s] WebsiteIcsModal probe failed (%s) %s", err_id, type(err).__name__, error_location(err))
            await _finish_deferred_response(
                interaction,
                content=tr(
                    lang,
                    f"⚠️ **探測校曆時發生暫時性錯誤**（追蹤碼 `{err_id}`），請稍後重試。\n👇 建議點下方 **「📆 離線循環」** 或 **「🏫 校曆庫」**：",
                    f"⚠️ **Temporary error probing calendar** (Ref `{err_id}`).\n👇 Try **`📆 Cycle Day`**, **`🏫 Weekly`**, or **`🏫 Cal Lib`** below:",
                ),
                embed=None,
                view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id, force_bind=True),
            )
            return

        try:
            with current_profile(self.db, self.user_id, self._revision):
                self._bind_school(info, custom_name)
        except StaleProfileError:
            await _finish_deferred_response(
                interaction, content=tr(lang, "⚠️ 課表已變更，請重新開啟 `/setup` 再綁定。",
                                        "⚠️ Timetable changed. Reopen `/setup` to bind the calendar."),
                view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id),
            )
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await _finish_deferred_response(
            interaction,
            content=tr(
                lang,
                f"✅ **成功綁定學校公開校曆！** 已自動抓回 `{info['cycle_days_count']}` 天循環日（Day 1–{info['cycle_length']}）與 `{info['events_count']}` 條活動。",
                f"✅ **School `.ics` calendar bound!** Fetched `{info['cycle_days_count']}` cycle days (Day 1–{info['cycle_length']}) & `{info['events_count']}` events.",
            ),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    def _bind_school(self, info: dict[str, Any], custom_name: str) -> None:
        target_key = info["school_key"]
        existing_sch = self.db.get_school(target_key)
        # Never let a user binding overwrite or re-mode a shared/directory school with changed feed URLs
        failed_urls = set(info.get("failed_probe_urls") or [])
        empty_urls = set(info.get("empty_probe_urls") or [])
        if existing_sch is not None:
            ex_cyc = (existing_sch.get("cycle_ics_url") or "").strip()
            ex_ev = (existing_sch.get("events_ics_url") or "").strip()
            ex_mode_chk = existing_sch.get("calendar_mode") or "ics"
            new_cyc = (info.get("cycle_ics_url") or "").strip()
            new_ev = (info.get("events_ics_url") or "").strip()
            prev_ev_failed_chk = bool(
                ex_ev
                and new_cyc == ex_cyc
                and (ex_ev in failed_urls or (not new_ev and info.get("events_probe_failed")))
            )
            effective_cyc = new_cyc or ex_cyc
            effective_ev = ex_ev if prev_ev_failed_chk else (new_ev or ex_ev)
            cycle_conflict = bool(ex_cyc and new_cyc and ex_cyc != new_cyc)
            is_shared = self.db.is_school_shared_or_directory(target_key, exclude_user_id=self.user_id)
            shared_feed_change = is_shared and (
                (effective_cyc, effective_ev) != (ex_cyc, ex_ev)
                or (bool(new_cyc) and ex_mode_chk not in ("ics", "hybrid"))
            )
            if cycle_conflict or shared_feed_change:
                pair_digest = hashlib.sha256(
                    json.dumps([new_cyc, new_ev], ensure_ascii=False).encode("utf-8")
                ).hexdigest()[:12]
                target_key = "usr-" + pair_digest
                existing_sch = self.db.get_school(target_key)
                if existing_sch is not None and (
                    (existing_sch.get("cycle_ics_url") or "").strip() != new_cyc
                    or (existing_sch.get("events_ics_url") or "").strip() != new_ev
                ):
                    target_key = f"usr-{secrets.token_hex(6)}"
                    existing_sch = None

        next_ext_events: Any
        last_err = "partial_rrule_unsupported" if info.get("has_incomplete_rrule") else ""
        if existing_sch is not None:
            display_name = existing_sch.get("name") or custom_name or info["name_hint"]
            short_name = existing_sch.get("short_name") or custom_name or display_name[:18]
            off_cfg_to_save = dict(existing_sch.get("offline_config") or {})
            cal_page_url = existing_sch.get("calendar_page_url") or info["calendar_page_url"]
            ex_cyc_cur = (existing_sch.get("cycle_ics_url") or "").strip()
            ex_ev_cur = (existing_sch.get("events_ics_url") or "").strip()
            cyc_url = info["cycle_ics_url"] or ex_cyc_cur
            prev_ev_failed = bool(
                ex_ev_cur
                and cyc_url == ex_cyc_cur
                and (ex_ev_cur in failed_urls or (not info["events_ics_url"] and info.get("events_probe_failed")))
            )
            prev_ev_confirmed_empty = bool(
                ex_ev_cur and cyc_url == ex_cyc_cur and ex_ev_cur in empty_urls
            )
            ev_url = (
                ex_ev_cur
                if (prev_ev_failed or prev_ev_confirmed_empty)
                else (info["events_ics_url"] or ex_ev_cur)
            )
            saved_cycle_len = max(int(info["cycle_length"] or 0), int(existing_sch.get("cycle_length") or 0)) or 6
            ex_mode = existing_sch.get("calendar_mode") or "ics"
            if ex_mode == "hybrid":
                saved_mode = "hybrid"
            elif not info["cycle_ics_url"] and ex_mode in ("offline", "odd_even", "weekly"):
                saved_mode = ex_mode
            else:
                saved_mode = "ics" if cyc_url else ex_mode
            # Prefer isolated external events cache when retaining an existing events_ics_url
            new_evs = list(info["event_ranges"] or [])
            inline_evs = list(
                info["inline_event_ranges"] if "inline_event_ranges" in info else new_evs
            )
            if prev_ev_confirmed_empty:
                merged_events = inline_evs
                next_ext_events = []
            elif prev_ev_failed or (
                ex_ev_cur and not info["events_ics_url"] and cyc_url == ex_cyc_cur
            ):
                cached_ext = existing_sch.get("cache_external_events")
                existing_evs = list(cached_ext) if cached_ext is not None else []
                seen_ev_keys = {(e.get("start"), e.get("end"), e.get("summary")) for e in existing_evs}
                base_cycle_evs = inline_evs if prev_ev_failed else new_evs
                merged_events = existing_evs + [
                    e for e in base_cycle_evs if (e.get("start"), e.get("end"), e.get("summary")) not in seen_ev_keys
                ]
                next_ext_events = cached_ext
                if prev_ev_failed or info.get("events_probe_failed") or cached_ext is None:
                    last_err = "events_feed_unavailable"
            else:
                merged_events = new_evs
                next_ext_events = (
                    list(info["external_events"])
                    if "external_events" in info
                    else (None if ev_url else [])
                )
        else:
            display_name = custom_name or info["name_hint"]
            short_name = custom_name or display_name[:18]
            off_cfg_to_save = {"user_submitted_ics": True}
            cal_page_url = info["calendar_page_url"]
            cyc_url = info["cycle_ics_url"]
            ev_url = info["events_ics_url"]
            saved_cycle_len = info["cycle_length"]
            saved_mode = "ics"
            merged_events = info["event_ranges"]
            next_ext_events = (
                list(info["external_events"])
                if "external_events" in info
                else (None if ev_url else [])
            )
        school = self.db.upsert_school(
            school_key=target_key,
            name=display_name,
            short_name=short_name,
            calendar_mode=saved_mode,
            calendar_page_url=cal_page_url,
            cycle_ics_url=cyc_url,
            events_ics_url=ev_url,
            cycle_length=saved_cycle_len,
            offline_config=off_cfg_to_save,
        )
        self.db.update_school_cache(
            target_key,
            cycle_days=info["cycle_days"] or (existing_sch.get("cache_cycle_days") if existing_sch else {}) or {},
            event_ranges=merged_events,
            synced_at_ts=self.setup.local_now().timestamp(),
            synced_at_local=self.setup.local_now().strftime("%Y-%m-%d %H:%M HKT"),
            last_error=last_err,
            external_events=next_ext_events,
        )
        self.db.leave_managed_class(self.user_id)
        self.db.upsert_user(self.user_id, school_key=school["school_key"], clear_calibration=True)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(self.db, interaction, error, source="WebsiteIcsModal")


def _format_bound_school_banner(school: dict[str, Any], lang: str = "zh-Hant") -> str:
    mode = school.get("calendar_mode")
    has_ev_ics = bool(school.get("events_ics_url"))
    if mode == "weekly":
        mode_desc = (
            tr(lang, "固定星期一至五＋官網活動 .ics", "Fixed Weekly (Mon–Fri) + Live Events .ics")
            if has_ev_ics
            else tr(lang, "固定星期一至五（小學／固定週）", "Fixed Weekly (Primary Mon–Fri)")
        )
    elif mode == "odd_even":
        mode_desc = tr(lang, "固定單雙周 (Week A/B)", "Fixed Odd/Even (Week A/B)")
    elif mode == "snapshot":
        mode_desc = tr(lang, f"校曆快照 · Day 1–{school['cycle_length']}", f"Snapshot · Day 1–{school['cycle_length']}")
    elif mode == "offline":
        mode_desc = (
            tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}＋官網活動 .ics", f"Cycle Day 1–{school['cycle_length']} + Live Events .ics")
            if has_ev_ics
            else tr(lang, f"離線循環周 · Day 1–{school['cycle_length']}", f"Offline Cycle · Day 1–{school['cycle_length']}")
        )
    else:
        mode_desc = tr(lang, f"官網 .ics · Day 1–{school['cycle_length']}", f"Live .ics · Day 1–{school['cycle_length']}")
    name = school.get("name") or school.get("short_name") or tr(lang, "已綁定學校", "Bound School")
    page_url = (school.get("calendar_page_url") or "").strip()
    url_line = f"\n🌐 {page_url}" if (page_url and mode in ("weekly", "offline")) else ""
    return tr(
        lang,
        f"📅 **目前已綁定校曆**：**{name}**（{mode_desc}）{url_line}\n"
        "如需刷新、颱風停課後手動校準，或更換其他學校校曆，請點下方按鈕：",
        f"📅 **Bound Calendar**: **{name}** ({mode_desc}){url_line}\n"
        "Use the buttons below to refresh, calibrate after typhoon suspensions, edit holidays, or switch calendars:",
    )


class CalendarMenuView(_OwnerScopedSubMenu):
    """Context-aware mobile calendar hub: shows bind options when unbound, or clean manage actions once bound."""

    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
        *,
        force_bind: bool = False,
    ) -> None:
        super().__init__(db, cooldowns, user_id)
        user = db.get_user(self.user_id)
        lang = normalize_lang((user or {}).get("language"))
        self.lang = lang
        school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        self.bound_school = school
        self.is_manage_mode = bool(school is not None and not force_bind)

        if self.is_manage_mode:
            assert school is not None
            if school.get("calendar_mode") == "ics":
                refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
            else:
                if school.get("events_ics_url") or (
                    school.get("calendar_mode") == "hybrid" and school.get("cycle_ics_url")
                ):
                    refresh_btn = discord.ui.Button(label=tr(lang, "🔄 刷新校曆", "🔄 Refresh"), style=discord.ButtonStyle.primary, row=0)
                    refresh_btn.callback = self._on_refresh  # type: ignore[method-assign]
                    self.add_item(refresh_btn)

                cal_btn = discord.ui.Button(label=tr(lang, "🌀 颱風校準", "🌀 Calibrate"), style=discord.ButtonStyle.primary, row=0)
                cal_btn.callback = self._on_calibrate  # type: ignore[method-assign]
                self.add_item(cal_btn)

                if school.get("calendar_mode") in ("offline", "odd_even", "weekly"):
                    edit_ev_btn = discord.ui.Button(label=tr(lang, "✏️ 假期與考試", "✏️ Holidays"), style=discord.ButtonStyle.primary, row=0)
                    edit_ev_btn.callback = self._on_edit_offline_events  # type: ignore[method-assign]
                    self.add_item(edit_ev_btn)

                switch_btn = discord.ui.Button(label=tr(lang, "🔀 更換校曆", "🔀 Switch"), style=discord.ButtonStyle.secondary, row=1)
                switch_btn.callback = self._on_switch_calendar  # type: ignore[method-assign]
                self.add_item(switch_btn)

                back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=1)
                back_btn.callback = self._on_back  # type: ignore[method-assign]
                self.add_item(back_btn)
        else:
            web_btn = discord.ui.Button(label=tr(lang, "🌐 官網/.ics", "🌐 Live .ics"), style=discord.ButtonStyle.primary, row=0)
            web_btn.callback = self._on_web_ics  # type: ignore[method-assign]
            self.add_item(web_btn)

            off_btn = discord.ui.Button(label=tr(lang, "📆 離線循環", "📆 Cycle Day"), style=discord.ButtonStyle.primary, row=0)
            off_btn.callback = self._on_offline  # type: ignore[method-assign]
            self.add_item(off_btn)

            wk_btn = discord.ui.Button(label=tr(lang, "🏫 小學固定週", "🏫 Weekly"), style=discord.ButtonStyle.primary, row=0)
            wk_btn.callback = self._on_weekly  # type: ignore[method-assign]
            self.add_item(wk_btn)

            oe_btn = discord.ui.Button(label=tr(lang, "🗓️ 單雙周", "🗓️ Odd/Even"), style=discord.ButtonStyle.primary, row=1)
            oe_btn.callback = self._on_odd_even  # type: ignore[method-assign]
            self.add_item(oe_btn)

            lib_btn = discord.ui.Button(label=tr(lang, "🏫 校曆庫", "🏫 Cal Lib"), style=discord.ButtonStyle.success, row=1)
            lib_btn.callback = self._on_cal_library  # type: ignore[method-assign]
            self.add_item(lib_btn)

            back_btn = discord.ui.Button(label=tr(lang, "⬅️ 返回主頁", "⬅️ Back"), style=discord.ButtonStyle.secondary, row=2)
            back_btn.callback = self._on_back  # type: ignore[method-assign]
            self.add_item(back_btn)

    async def _on_web_ics(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(WebsiteIcsModal, self.db, self.cooldowns, self.user_id))

    async def _on_offline(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(OfflineCalendarModal, self.db, self.cooldowns, self.user_id))

    async def _on_weekly(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(WeeklyCalendarModal, self.db, self.cooldowns, self.user_id))

    async def _on_odd_even(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(OddEvenCalendarModal, self.db, self.cooldowns, self.user_id))

    async def _on_cal_library(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        snap_count = self.db.count_calendar_snapshots()
        dir_counts = self.db.count_directory_schools()
        if snap_count + dir_counts["total"] == 0:
            lib_content = tr(
                lang,
                "🏫 **校級校曆庫**：目前尚未收錄校曆，請點「📋 校曆 Prompt」用免費 AI 轉 JSON，成為本校第一位建檔同學！",
                "🏫 **School Calendar Library**: No calendars saved yet — tap **`📋 Cal Prompt`** to convert your school calendar with any free AI!",
            )
        else:
            lib_content = tr(
                lang,
                f"🏫 **校級校曆庫**（已收錄循環 `.ics` `{dir_counts['ics_cycle']}` 間 · 活動 `.ics` `{dir_counts['ics_events']}` 間 · 官網動態校曆 `{dir_counts['web_calendar']}` 間 · 校曆快照 `{snap_count}` 份；點「🔎 搜尋校曆庫」輸入校名或網址即可 1 秒綁定）：",
                f"🏫 **School Calendar Library** (`{dir_counts['ics_cycle']}` live `.ics` · `{dir_counts['ics_events']}` events `.ics` · `{dir_counts['web_calendar']}` web calendars · `{snap_count}` snapshot(s) — tap **`🔎 Search`** to find and bind your school in 1 second):",
            )
        await interaction.response.edit_message(
            content=lib_content,
            embed=None,
            view=self._open(CalendarLibraryView, self.db, self.cooldowns, self.user_id),
        )

    async def _on_calibrate(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🌀 **颱風／黑雨／特別停課後手動校準**：可手動指定某日起實際為 Day X（或單雙周 Week A/B），或一鍵恢復跟隨官網。",
                "🌀 **Typhoon / Rainstorm Calibration**: Override what Day X (or Week A/B) applies from a given date, or reset to the original calendar.",
            ),
            embed=None,
            view=self._open(CalibrationView, self.db, self.user_id, self.cooldowns, from_setup=True),
        )

    async def _on_edit_offline_events(self, interaction: discord.Interaction) -> None:
        await interaction.response.send_modal(self._open(EditOfflineEventsModal, self.db, self.cooldowns, self.user_id))

    async def _on_switch_calendar(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(
                lang,
                "🔀 **更換學校校曆**：請選擇新的校曆來源（切換後會自動覆蓋舊校曆綁定）：",
                "🔀 **Switch School Calendar**: Choose a new calendar mode (replaces your current binding):",
            ),
            embed=None,
            view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id, force_bind=True),
        )

    async def _on_refresh(self, interaction: discord.Interaction) -> None:
        lang = _user_lang(self.db, self.user_id)
        wait_s = self.cooldowns.check_and_touch(self.user_id, "ics_refresh", 10.0)
        if wait_s > 0:
            await interaction.response.send_message(
                tr(lang, f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", f"⏳ Recently refreshed — please wait `{wait_s}`s!"),
                ephemeral=True,
            )
            return
        cur_user = self.db.get_user(self.user_id)
        cur_school = self.db.get_school(cur_user["school_key"]) if (cur_user and cur_user.get("school_key")) else None
        if not cur_school:
            await self._go_home(interaction)
            return
        old_key = (self.bound_school or {}).get("school_key")
        has_live = bool(
            (cur_school.get("calendar_mode") in ("ics", "hybrid") and cur_school.get("cycle_ics_url"))
            or cur_school.get("events_ics_url")
        )
        if (old_key and cur_school["school_key"] != old_key) or not has_live:
            banner = _format_bound_school_banner(cur_school, lang)
            await interaction.response.edit_message(
                content=tr(
                    lang,
                    f"ℹ️ 你的學校校曆已變更，已為你更新面板：\n\n{banner}",
                    f"ℹ️ Your bound school calendar changed — panel updated:\n\n{banner}",
                ),
                embed=None,
                view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id, force_bind=False),
            )
            return
        await interaction.response.defer()
        res = await asyncio.to_thread(self.setup.refresh, self.db, cur_school["school_key"], force=True, lang=lang)
        fresh_school = self.db.get_school(cur_school["school_key"]) or cur_school
        banner = _format_bound_school_banner(fresh_school, lang)
        if res.get("live_ok") and res.get("last_error"):
            status_line = f"⚠️ {res['last_error']}"
        elif res.get("live_ok"):
            if fresh_school.get("calendar_mode") not in ("ics", "hybrid") and int(res.get("cycle_days_count") or 0) == 0:
                status_line = tr(
                    lang,
                    f"✅ **已刷新官網活動 `.ics`！**（共 `{res['event_ranges_count']}` 條官方假期與活動 · `{res['synced_at_local']}`）",
                    f"✅ **Live events `.ics` refreshed!** (`{res['event_ranges_count']}` official holidays/events · `{res['synced_at_local']}`)",
                )
            else:
                status_line = tr(
                    lang,
                    f"✅ **已刷新官網校曆！**（共 `{res['cycle_days_count']}` 天循環日 · `{res['event_ranges_count']}` 條活動 · `{res['synced_at_local']}`）",
                    f"✅ **Live `.ics` calendar refreshed!** (`{res['cycle_days_count']}` cycle days · `{res['event_ranges_count']}` events · `{res['synced_at_local']}`)",
                )
        else:
            err_s = res.get("last_error") or tr(lang, "暫時無法存取", "temporarily unreachable")
            status_line = tr(
                lang,
                f"⚠️ 本次刷新未能連線官網（`{err_s}`），已自動沿用本地快取。",
                f"⚠️ Could not reach school server (`{err_s}`); using cached calendar.",
            )
        await _finish_deferred_response(
            interaction,
            content=f"{status_line}\n\n{banner}",
            embed=None,
            view=self._open(CalendarMenuView, self.db, self.cooldowns, self.user_id, force_bind=False),
        )

    async def _on_back(self, interaction: discord.Interaction) -> None:
        await self._go_home(interaction)
