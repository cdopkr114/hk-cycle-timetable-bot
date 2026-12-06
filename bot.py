#!/usr/bin/env python3
"""
bot.py
HK Cycle Timetable Bot v2.0 — Single-process Python + SQLite Discord bot tailored
for Hong Kong secondary schools (Day 1–N cycle days, compressed timetables,
dual-track zero-AI-cost import, offline cycle engine + Typhoon calibration,
10-second classmate share codes, User Install & persistent timetable cards).
"""

from __future__ import annotations

import asyncio
import os
import secrets
import sys
import time
import traceback
from pathlib import Path
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

from ai_calendar_client import MAX_CALENDAR_UPLOAD_BYTES, parse_calendar_file_with_capped_ai
from calendar_parser import CALENDAR_AI_CONVERSION_PROMPT
from db import CooldownManager, TimetableDB
from schedule_engine import (
    build_user_schedule_payload,
    get_local_now,
    sync_school_calendar,
)
from timetable_parser import (
    MAX_PDF_BYTES,
    parse_ai_json_timetable,
    parse_timetable_pdf,
)
from ui_embeds import build_setup_dashboard_embed, build_timetable_embed
from ui_setup import (
    CalendarLibraryView,
    CalibrationModal,
    CalibrationView,
    ElectivePickerView,
    SetupDashboardView,
    SnapshotPreviewConfirmView,
    TimetableMenuView,
    apply_demo_profile,
    apply_template_to_user,
    build_snapshot_preview_text,
)

MAX_JSON_BYTES = 512 * 1024  # 512 KB

TIMETABLE_MENU_OPTIONS: list[tuple[str, str, str, str]] = [
    ("next_school", "下一個上課天（預設）", "🎒", "自動定位最近一個上課日（放學後自動切換下一天）"),
    ("today", "今天", "📅", "查看今天的校曆與個人課表"),
    ("tomorrow", "明天", "🌅", "查看明天的校曆與個人課表"),
    ("day_after", "後天", "🗓️", "查看後天的校曆與個人課表"),
    ("week", "本周（未來 7 天）", "📆", "按天分欄速覽未來 7 天活動與課表"),
    ("refresh", "刷新官網校曆", "🔄", "立即直連學校公開日曆源重新抓取最新數據"),
]


def _check_card_owner(interaction: discord.Interaction, fallback_owner_id: str | None = None) -> bool:
    """
    Verify card ownership even after bot restarts (persistent views):
    uses Discord's message.interaction_metadata.user when present, falling back to owner_id.
    """
    msg = getattr(interaction, "message", None)
    meta = getattr(msg, "interaction_metadata", None) if msg is not None else None
    orig_user = getattr(meta, "user", None)
    if orig_user is not None:
        return str(orig_user.id) == str(interaction.user.id)
    if fallback_owner_id:
        return str(interaction.user.id) == str(fallback_owner_id)
    return True


class PersistentTimetableSelect(discord.ui.Select):
    """Persistent dropdown select surviving timeouts and bot restarts."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        owner_id: str | None = None,
        active_mode: str = "next_school",
        calendar_mode: str | None = None,
    ) -> None:
        self.db = db
        self.cooldowns = cooldowns
        self.owner_id = owner_id
        include_refresh = calendar_mode in (None, "ics", "hybrid")
        active_opts = (
            TIMETABLE_MENU_OPTIONS
            if include_refresh
            else [opt for opt in TIMETABLE_MENU_OPTIONS if opt[0] != "refresh"]
        )
        options = [
            discord.SelectOption(
                label=label,
                value=val,
                emoji=emoji,
                description=desc,
                default=(val == active_mode),
            )
            for val, label, emoji, desc in active_opts
        ]
        placeholder = (
            "📋 切換課表視角（預設下一個上課天 / 本周 / 刷新）..."
            if include_refresh
            else "📋 切換課表視角（預設下一個上課天 / 本周）..."
        )
        super().__init__(
            custom_id="hk_tt:mode_select",
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=options,
            row=0,
        )

    async def callback(self, select_interaction: discord.Interaction) -> None:
        if not _check_card_owner(select_interaction, self.owner_id):
            await select_interaction.response.send_message(
                "這是另一位同學的課表卡片，自己敲 `/timetable` 就能查你的課表哦！",
                ephemeral=True,
            )
            return

        uid = str(select_interaction.user.id)
        chosen = self.values[0]
        if chosen == "refresh":
            wait_s = self.cooldowns.check_and_touch(uid, "ics_refresh", 10.0)
            if wait_s > 0:
                await select_interaction.response.send_message(
                    f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！",
                    ephemeral=True,
                )
                return

        await select_interaction.response.defer()
        payload, runtime_cfg = await asyncio.to_thread(
            build_user_schedule_payload,
            self.db,
            uid,
            mode=chosen,
            custom="",
            now_dt=get_local_now(),
        )
        embed = build_timetable_embed(payload, runtime_cfg)
        next_active = "next_school" if chosen == "refresh" else chosen
        is_ephemeral = bool(getattr(getattr(select_interaction.message, "flags", None), "ephemeral", False))
        cal_mode = payload.get("calendar_mode")
        await select_interaction.edit_original_response(
            embed=embed,
            view=PersistentTimetableView(
                db=self.db,
                cooldowns=self.cooldowns,
                owner_id=uid,
                active_mode=next_active,
                calendar_mode=cal_mode,
                show_publish=bool(is_ephemeral and select_interaction.guild is not None),
                show_calibrate=bool(cal_mode and cal_mode != "unconfigured"),
            ),
        )


class PersistentTimetableView(discord.ui.View):
    """Persistent timetable card view (timeout=None + fixed custom_ids) that never expires."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        owner_id: str | None = None,
        active_mode: str = "next_school",
        calendar_mode: str | None = None,
        show_publish: bool = True,
        show_calibrate: bool = True,
    ) -> None:
        super().__init__(timeout=None)
        self.db = db
        self.cooldowns = cooldowns
        self.owner_id = owner_id
        self.add_item(
            PersistentTimetableSelect(
                db=db,
                cooldowns=cooldowns,
                owner_id=owner_id,
                active_mode=active_mode,
                calendar_mode=calendar_mode,
            )
        )
        if not show_calibrate:
            self.remove_item(self.quick_calibrate_btn)
        if not show_publish:
            self.remove_item(self.publish_card_btn)

    @discord.ui.button(
        label="🌀 颱風/校準 Day",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:quick_calibrate",
        row=1,
    )
    async def quick_calibrate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _check_card_owner(interaction, self.owner_id):
            await interaction.response.send_message("請自行敲 `/calibrate` 校準你自己的課表哦！", ephemeral=True)
            return
        uid = str(interaction.user.id)
        user = self.db.get_user(uid)
        school = self.db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
        if school is None:
            await interaction.response.send_message("請先輸入 `/setup` 綁定學校校曆後再校準哦！", ephemeral=True)
            return
        await interaction.response.send_modal(CalibrationModal(self.db, uid))

    @discord.ui.button(
        label="📢 公開分享到頻道",
        style=discord.ButtonStyle.secondary,
        custom_id="hk_tt:publish_card",
        row=1,
    )
    async def publish_card_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not _check_card_owner(interaction, self.owner_id):
            await interaction.response.send_message("只有卡片本人可以公開分享哦！", ephemeral=True)
            return
        msg = getattr(interaction, "message", None)
        embeds = getattr(msg, "embeds", None) or []
        if not embeds:
            await interaction.response.send_message("這張訊息沒有可分享的課表卡片哦。", ephemeral=True)
            return
        await interaction.response.send_message(embed=embeds[0], ephemeral=False)


class TimetableBotClient(discord.Client):
    """Discord client handling persistent views, idempotent slash sync, and desensitized error codes."""

    def __init__(
        self,
        *,
        db: TimetableDB,
        cooldowns: CooldownManager,
        allowed_channel_ids: set[int] | None = None,
        dev_guild_id: int | None = None,
    ) -> None:
        super().__init__(intents=discord.Intents.default())
        self.db = db
        self.cooldowns = cooldowns
        self.allowed_channel_ids = allowed_channel_ids or set()
        self.dev_guild_id = dev_guild_id
        self.tree = app_commands.CommandTree(self)
        self.tree.on_error = self._on_app_command_error  # type: ignore[method-assign]
        self._synced = False
        self._views_registered = False
        self._last_backup_ts = 0.0
        self._bg_task: asyncio.Task[Any] | None = None
        self._dm_task: asyncio.Task[Any] | None = None
        self._register_commands()

    def _is_channel_allowed(self, interaction: discord.Interaction) -> bool:
        if not self.allowed_channel_ids or interaction.guild is None:
            return True
        return interaction.channel_id in self.allowed_channel_ids

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> str:
        """Log sanitized stack trace with short tracking ID (never logging user data or tokens)."""
        err_id = f"ERR-{secrets.token_hex(2).upper()}"
        orig = getattr(error, "original", error)
        cmd_name = getattr(getattr(interaction, "command", None), "name", "unknown")
        print(f"[{err_id}] AppCommand error in /{cmd_name}: {type(orig).__name__}", file=sys.stderr)
        traceback.print_exception(type(orig), orig, orig.__traceback__, file=sys.stderr)

        user_msg = (
            f"⚠️ 處理指令時遇到未預期錯誤（追蹤碼：`{err_id}`）。\n"
            "請稍後重試；若持續發生，可把這組追蹤碼回報給開發者排查（系統不會記錄你的課表或聊天內容）。"
        )
        try:
            if interaction.response.is_done():
                await interaction.followup.send(user_msg, ephemeral=True)
            else:
                await interaction.response.send_message(user_msg, ephemeral=True)
        except Exception:
            pass
        return err_id

    def _register_commands(self) -> None:
        db = self.db
        cooldowns = self.cooldowns

        class UnconfiguredView(discord.ui.View):
            def __init__(self, owner_id: str) -> None:
                super().__init__(timeout=300)
                self.owner_id = owner_id

            @discord.ui.button(label="🛠️ 開啟 20 秒設定精靈", style=discord.ButtonStyle.primary)
            async def open_setup_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                if str(interaction.user.id) != self.owner_id:
                    await interaction.response.send_message("請自行敲 `/setup` 開啟設定精靈哦！", ephemeral=True)
                    return
                user = db.get_user(self.owner_id)
                school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                await interaction.response.edit_message(
                    content=None,
                    embed=build_setup_dashboard_embed(user, school),
                    view=SetupDashboardView(db, self.owner_id, cooldowns),
                )

            @discord.ui.button(label="✨ 一鍵載入虛構示例體驗", style=discord.ButtonStyle.success)
            async def load_demo_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                if str(interaction.user.id) != self.owner_id:
                    await interaction.response.send_message("請自行點擊體驗哦！", ephemeral=True)
                    return
                apply_demo_profile(db, self.owner_id)
                payload, runtime_cfg = await asyncio.to_thread(
                    build_user_schedule_payload,
                    db,
                    self.owner_id,
                    mode="next_school",
                    now_dt=get_local_now(),
                )
                is_ephemeral = bool(getattr(getattr(interaction.message, "flags", None), "ephemeral", False))
                await interaction.response.edit_message(
                    content="✨ **已載入示例課表！** 隨時可敲 `/setup` 換成你自己的學校與課表。",
                    embed=build_timetable_embed(payload, runtime_cfg),
                    view=PersistentTimetableView(
                        db=db,
                        cooldowns=cooldowns,
                        owner_id=self.owner_id,
                        active_mode="next_school",
                        calendar_mode="offline",
                        show_publish=bool(interaction.guild is not None and is_ephemeral),
                        show_calibrate=True,
                    ),
                )

        @self.tree.command(
            name="setup",
            description="20 秒手機設定精靈：綁定校曆（官網/離線/單雙周/校曆庫）、上傳課表 PDF、AI 轉 JSON 或輸入分享碼",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.rename(
            pdf="課表pdf",
            json_file="json檔案",
            json_text="貼上json",
            share_code="同班分享碼",
            calendar_file="校曆檔",
        )
        @app_commands.describe(
            pdf="可選：直接上傳學校班別課表 PDF（上限 2 MB，零 AI 費用自動識別選修）",
            json_file="可選：上傳由免費 AI 轉好的課表 .json 檔案（上限 512 KB）",
            json_text="可選：直接貼上 AI 轉好的課表 JSON 文字（上限 6000 字，切 App 問完 AI 回來一步直達！）",
            share_code="可選：貼上同班同學的分享碼（例如 HK-7F3K9A），10 秒套用！",
            calendar_file="可選：上傳全學年校曆 PDF 或截圖（上限 2 MB，精確去重＋星期交叉校驗）",
        )
        async def slash_setup(
            interaction: discord.Interaction,
            pdf: discord.Attachment | None = None,
            json_file: discord.Attachment | None = None,
            json_text: str | None = None,
            share_code: str | None = None,
            calendar_file: discord.Attachment | None = None,
        ) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return

            uid = str(interaction.user.id)
            # In private DMs, keep setup messages persistent so switching apps to ask AI never loses context
            is_ephemeral = interaction.guild is not None

            # Fast-path 1: 10-second classmate share code
            if share_code and share_code.strip():
                redeemed = db.redeem_share_code(share_code)
                if redeemed is None:
                    await interaction.response.send_message(
                        "⚠️ 找不到這個分享碼，或該分享碼已過期／已被刪除。",
                        ephemeral=True,
                    )
                    return
                tpl = (redeemed["payload"] or {}).get("template") or {}
                _, needs_picker = apply_template_to_user(db, uid, tpl, school_key=redeemed["school_key"] or None)
                if needs_picker:
                    await interaction.response.send_message(
                        f"✅ **成功套用同班分享碼 `{redeemed['code']}`！**\n👇 請點選你自己的選修科目，按確認即完成設定：",
                        view=ElectivePickerView(db, uid, tpl, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.response.send_message(
                        f"✅ **成功套用同班分享碼 `{redeemed['code']}`！** 現在直接敲 `/timetable` 就能查課表啦！",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                return

            # Fast-path 2: Track A PDF upload
            if pdf is not None:
                wait_s = cooldowns.check_and_touch(uid, "pdf_parse", 12.0)
                if wait_s > 0:
                    await interaction.response.send_message(f"⏳ 請 `{wait_s}` 秒後再上傳 PDF。", ephemeral=True)
                    return
                if pdf.size > MAX_PDF_BYTES:
                    await interaction.response.send_message(
                        "⚠️ PDF 檔案超過 `2 MB` 上限，請只匯出課表那一頁再上傳！",
                        ephemeral=True,
                    )
                    return
                await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
                raw_bytes = await pdf.read()
                parsed = await asyncio.to_thread(parse_timetable_pdf, raw_bytes)
                if not parsed["ok"]:
                    await interaction.followup.send(
                        f"⚠️ **PDF 解析未完整**：\n{parsed['error']}",
                        view=TimetableMenuView(db, cooldowns, uid),
                        ephemeral=is_ephemeral,
                    )
                    return
                tpl = parsed["template"]
                _, needs_picker = apply_template_to_user(db, uid, tpl)
                warn_txt = ("\n⚠️ " + "\n⚠️ ".join(parsed["warnings"])) if parsed.get("warnings") else ""
                if needs_picker:
                    await interaction.followup.send(
                        f"✅ **PDF 課表解析成功！**（識別出 `{len(tpl['grid'])}` 個循環日、共 `{len(tpl['elective_groups'])}` 組選修）{warn_txt}\n"
                        "👇 請點選你的個人選修科目：",
                        view=ElectivePickerView(db, uid, tpl, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.followup.send(
                        f"✅ **PDF 課表匯入成功！**（識別出 `{len(tpl['grid'])}` 個循環日）{warn_txt}",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                return

            # Fast-path 3a: Track B direct JSON text paste (supports up to 6,000 chars)
            if json_text and json_text.strip():
                parsed = parse_ai_json_timetable(json_text)
                if not parsed["ok"]:
                    await interaction.response.send_message(
                        f"⚠️ **JSON 匯入失敗**：{parsed['error']}",
                        ephemeral=True,
                    )
                    return
                tpl = parsed["template"]
                _, needs_picker = apply_template_to_user(db, uid, tpl)
                if needs_picker:
                    await interaction.response.send_message(
                        "✅ **JSON 課表匯入成功！** 👇 請點選你的個人選修科目：",
                        view=ElectivePickerView(db, uid, tpl, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.response.send_message(
                        "✅ **JSON 課表匯入成功！**",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                return

            # Fast-path 3b: Track B .json file upload
            if json_file is not None:
                if json_file.size > MAX_JSON_BYTES:
                    await interaction.response.send_message("⚠️ JSON 檔案過大（上限 512 KB）。", ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
                raw_txt = (await json_file.read()).decode("utf-8", errors="replace")
                parsed = parse_ai_json_timetable(raw_txt)
                if not parsed["ok"]:
                    await interaction.followup.send(f"⚠️ **JSON 匯入失敗**：{parsed['error']}", ephemeral=is_ephemeral)
                    return
                tpl = parsed["template"]
                _, needs_picker = apply_template_to_user(db, uid, tpl)
                if needs_picker:
                    await interaction.followup.send(
                        "✅ **JSON 課表匯入成功！** 👇 請點選你的個人選修科目：",
                        view=ElectivePickerView(db, uid, tpl, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.followup.send(
                        "✅ **JSON 課表匯入成功！**",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                return

            # Fast-path 4: School calendar PDF / image upload (exact SHA-256 + capped opt-in AI + weekday cross-check)
            if calendar_file is not None:
                wait_s = cooldowns.check_and_touch(uid, "calendar_parse", 15.0)
                if wait_s > 0:
                    await interaction.response.send_message(f"⏳ 請 `{wait_s}` 秒後再上傳校曆檔案。", ephemeral=True)
                    return
                if calendar_file.size > MAX_CALENDAR_UPLOAD_BYTES:
                    await interaction.response.send_message(
                        "⚠️ 校曆檔案超過 `2 MB` 上限，請只上傳單頁校曆或清晰截圖！",
                        ephemeral=True,
                    )
                    return
                await interaction.response.defer(ephemeral=is_ephemeral, thinking=True)
                raw_bytes = await calendar_file.read()
                fname = (calendar_file.filename or "").lower()
                mime = (calendar_file.content_type or "").split(";", 1)[0].strip().lower()
                if not mime:
                    if fname.endswith(".pdf"):
                        mime = "application/pdf"
                    elif fname.endswith(".png"):
                        mime = "image/png"
                    elif fname.endswith((".jpg", ".jpeg")):
                        mime = "image/jpeg"
                    elif fname.endswith(".webp"):
                        mime = "image/webp"

                parsed = await asyncio.to_thread(
                    parse_calendar_file_with_capped_ai,
                    db,
                    uid,
                    raw_bytes,
                    mime_type=mime,
                )
                if parsed.get("cached_snapshot") is not None:
                    snap = parsed["cached_snapshot"]
                    db.adopt_calendar_snapshot(uid, snap["snapshot_id"])
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.followup.send(
                        f"✅ **命中完全相同原檔快取（零 AI 消耗）！** 已直接套用 **{snap['school_name']}** 校曆快照 `{snap['snapshot_id']}`（{snap['academic_year']}）。",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=is_ephemeral,
                    )
                elif parsed.get("ok") and parsed.get("needs_confirmation"):
                    draft = parsed["draft"]
                    preview = build_snapshot_preview_text(
                        draft,
                        warnings=parsed.get("warnings"),
                        checked_weekdays=int(parsed.get("checked_weekdays") or 0),
                        ai_used=True,
                        ai_provider=str(parsed.get("ai_provider") or ""),
                    )
                    await interaction.followup.send(
                        content=preview,
                        view=SnapshotPreviewConfirmView(db, cooldowns, uid, draft),
                        ephemeral=is_ephemeral,
                    )
                elif parsed.get("fallback_to_prompt"):
                    guide_embed = discord.Embed(
                        title="📋 改用免費自助 Prompt 建立校曆快照",
                        description=(
                            f"{parsed['error']}\n\n"
                            "1️⃣ **長按本訊息 → 點「複製文字」**，只會複製上方純 Prompt，連同校曆丟給任意免費 AI\n"
                            "2️⃣ 複製 AI 輸出的 JSON，點下方綠色按鈕 **「📥 貼校曆 JSON」** 匯入！"
                        ),
                        color=0xF5A623,
                    )
                    await interaction.followup.send(
                        content=CALENDAR_AI_CONVERSION_PROMPT,
                        embed=guide_embed,
                        view=CalendarLibraryView(db, cooldowns, uid, show_prompt_btn=False),
                        ephemeral=is_ephemeral,
                    )
                else:
                    await interaction.followup.send(
                        f"⚠️ **校曆處理失敗**：{parsed.get('error', '未知錯誤')}",
                        view=CalendarLibraryView(db, cooldowns, uid),
                        ephemeral=is_ephemeral,
                    )
                return

            # Default: open dashboard (ephemeral in guilds, persistent in private DMs)
            user = db.get_user(uid)
            school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            await interaction.response.send_message(
                embed=build_setup_dashboard_embed(user, school),
                view=SetupDashboardView(db, uid, cooldowns),
                ephemeral=is_ephemeral,
            )

        @self.tree.command(
            name="timetable",
            description="即時校曆與循環課表卡片（預設下一個上課天；群組內預設僅自己可見，支援個人直裝）",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        @app_commands.rename(option="選項", custom="指定日期", private="僅自己可見")
        @app_commands.describe(
            option="下拉選擇視角（留空預設顯示「下一個上課天」）",
            custom="可選：手動輸入 Day 3、12-07 或 2027-01-05",
            private="留空時於群組預設僅自己可見（社恐友善）；設為 False 則公開發送",
        )
        @app_commands.choices(
            option=[
                app_commands.Choice(name="🎒 下一個上課天（預設）", value="next_school"),
                app_commands.Choice(name="📅 今天", value="today"),
                app_commands.Choice(name="🌅 明天", value="tomorrow"),
                app_commands.Choice(name="🗓️ 後天", value="day_after"),
                app_commands.Choice(name="📆 本周（未來 7 天）", value="week"),
                app_commands.Choice(name="🔄 刷新官網校曆", value="refresh"),
            ]
        )
        async def slash_timetable(
            interaction: discord.Interaction,
            option: app_commands.Choice[str] | None = None,
            custom: str | None = None,
            private: bool | None = None,
        ) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return

            uid = str(interaction.user.id)
            mode_val = option.value if option is not None else "next_school"
            is_ephemeral = (interaction.guild is not None) if private is None else private

            if mode_val == "refresh":
                wait_s = cooldowns.check_and_touch(uid, "ics_refresh", 10.0)
                if wait_s > 0:
                    await interaction.response.send_message(f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", ephemeral=True)
                    return

            await interaction.response.defer(thinking=True, ephemeral=is_ephemeral)
            payload, runtime_cfg = await asyncio.to_thread(
                build_user_schedule_payload,
                db,
                uid,
                mode=mode_val,
                custom=(custom or "").strip(),
                now_dt=get_local_now(),
            )
            embed = build_timetable_embed(payload, runtime_cfg)
            if payload.get("kind") == "unconfigured":
                await interaction.followup.send(embed=embed, view=UnconfiguredView(uid), ephemeral=True)
                return

            active = "next_school" if payload.get("mode") == "refresh" else payload.get("mode", mode_val)
            cal_mode = payload.get("calendar_mode")
            await interaction.followup.send(
                embed=embed,
                view=PersistentTimetableView(
                    db=db,
                    cooldowns=cooldowns,
                    owner_id=uid,
                    active_mode=active,
                    calendar_mode=cal_mode,
                    show_publish=bool(is_ephemeral and interaction.guild is not None),
                    show_calibrate=bool(cal_mode and cal_mode != "unconfigured"),
                ),
                ephemeral=is_ephemeral,
            )

        @self.tree.command(
            name="calibrate",
            description="🌀 颱風／黑雨／特別停課後一鍵手動校準今天是 Day X（或恢復跟隨官網）",
        )
        @app_commands.allowed_installs(guilds=True, users=True)
        @app_commands.allowed_contexts(guilds=True, dms=True, private_channels=True)
        async def slash_calibrate(interaction: discord.Interaction) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return
            uid = str(interaction.user.id)
            user = db.get_user(uid)
            school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            if school is None:
                await interaction.response.send_message(
                    "你還沒有綁定學校校曆哦！請先輸入 `/setup` 綁定校曆後再校準。",
                    ephemeral=True,
                )
                return
            await interaction.response.send_message(
                "🌀 **颱風／黑雨後循環日校準面板**：",
                view=CalibrationView(db, uid),
                ephemeral=True,
            )

    async def periodic_ics_refresh_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                schools = await asyncio.to_thread(self.db.list_active_ics_schools)
                for sch in schools:
                    if self.is_closed():
                        break
                    await asyncio.to_thread(sync_school_calendar, self.db, sch["school_key"], force=False)
                    await asyncio.sleep(2)
                # Daily online SQLite backup (keeps last 7 snapshots under data/backups/)
                now_ts = time.time()
                if now_ts - self._last_backup_ts >= 24 * 3600:
                    await asyncio.to_thread(self.db.backup_to)
                    self._last_backup_ts = now_ts
            except Exception as err:
                print(f"⚠️ Background sync/backup warning: {type(err).__name__}: {err}", file=sys.stderr)
            await asyncio.sleep(6 * 3600)

    async def dispatch_due_dm_pushes(self, now_dt: datetime | None = None) -> dict[str, int]:
        """Deliver nightly next-school-day timetable cards to users whose HKT push time is due."""
        current = now_dt or get_local_now()
        local_date_iso = current.date().isoformat()
        current_hm = current.strftime("%H:%M")
        due_users = await asyncio.to_thread(self.db.list_due_dm_push_users, local_date_iso, current_hm)

        stats = {"sent": 0, "skipped": 0, "forbidden_disabled": 0, "errors": 0}
        for u in due_users:
            if self.is_closed():
                break
            uid = u["discord_user_id"]
            if not u.get("cycle_days"):
                await asyncio.to_thread(self.db.mark_dm_pushed, uid, local_date_iso)
                stats["skipped"] += 1
                continue

            payload, runtime_cfg = await asyncio.to_thread(
                build_user_schedule_payload,
                self.db,
                uid,
                mode="next_school",
                now_dt=current,
            )
            if payload.get("kind") != "single" or payload.get("not_found"):
                await asyncio.to_thread(self.db.mark_dm_pushed, uid, local_date_iso)
                stats["skipped"] += 1
                continue

            try:
                uid_int = int(uid)
                discord_user = self.get_user(uid_int)
                if discord_user is None:
                    discord_user = await self.fetch_user(uid_int)
                embed = build_timetable_embed(payload, runtime_cfg)
                await discord_user.send(
                    content="🌙 **每晚課表小提醒：下一個上課天的課表來啦！**",
                    embed=embed,
                )
                await asyncio.to_thread(self.db.mark_dm_pushed, uid, local_date_iso)
                stats["sent"] += 1
            except discord.Forbidden:
                await asyncio.to_thread(self.db.update_user_dm_push, uid, enabled=False)
                stats["forbidden_disabled"] += 1
            except Exception as err:
                print(f"⚠️ Nightly DM push warning: {type(err).__name__}", file=sys.stderr)
                stats["errors"] += 1
        return stats

    async def nightly_dm_push_loop(self) -> None:
        await self.wait_until_ready()
        while not self.is_closed():
            try:
                await self.dispatch_due_dm_pushes()
            except Exception as err:
                print(f"⚠️ Nightly DM scheduler warning: {type(err).__name__}: {err}", file=sys.stderr)
            await asyncio.sleep(60)

    async def setup_hook(self) -> None:
        if not self._views_registered:
            self.add_view(PersistentTimetableView(db=self.db, cooldowns=self.cooldowns))
            self._views_registered = True
        if not self._synced:
            if self.dev_guild_id:
                guild_obj = discord.Object(id=self.dev_guild_id)
                self.tree.copy_global_to(guild=guild_obj)
                await self.tree.sync(guild=guild_obj)
            else:
                await self.tree.sync()
            self._synced = True
        if self._bg_task is None or self._bg_task.done():
            self._bg_task = asyncio.create_task(self.periodic_ics_refresh_loop())
        if self._dm_task is None or self._dm_task.done():
            self._dm_task = asyncio.create_task(self.nightly_dm_push_loop())

    async def on_ready(self) -> None:
        print(f"✅ HK Cycle Timetable Bot online as {self.user}")

    async def close(self) -> None:
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
        if self._dm_task is not None and not self._dm_task.done():
            self._dm_task.cancel()
        await super().close()


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent / ".env")
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    if not token or token == "your_discord_bot_token_here":
        raise SystemExit("請先於 .env 填寫 DISCORD_BOT_TOKEN！（建議以 chmod 600 .env 保護金鑰）")

    raw_channels = os.getenv("ALLOWED_CHANNEL_IDS", "").strip()
    allowed_channel_ids = {int(x.strip()) for x in raw_channels.split(",") if x.strip().isdigit()}

    raw_dev_guild = os.getenv("DEV_GUILD_ID", "").strip()
    dev_guild_id = int(raw_dev_guild) if raw_dev_guild.isdigit() else None

    db = TimetableDB()
    cooldowns = CooldownManager()
    client = TimetableBotClient(
        db=db,
        cooldowns=cooldowns,
        allowed_channel_ids=allowed_channel_ids,
        dev_guild_id=dev_guild_id,
    )

    try:
        client.run(token)
    finally:
        db.close()


if __name__ == "__main__":
    main()
