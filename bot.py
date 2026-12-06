#!/usr/bin/env python3
"""
bot.py
HK Cycle Timetable Bot v2.0 — Single-process Python + SQLite Discord bot tailored
for Hong Kong secondary schools (Day 1–N cycle days, compressed timetables,
dual-track zero-AI-cost import, offline cycle engine + Typhoon calibration, and
10-second classmate share codes).
"""

from __future__ import annotations

import asyncio
import os
from typing import Any

import discord
from discord import app_commands
from dotenv import load_dotenv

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
    CalibrationModal,
    CalibrationView,
    ElectivePickerView,
    SetupDashboardView,
    apply_demo_profile,
    apply_template_to_user,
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


class TimetableBotClient(discord.Client):
    """Discord client handling one-time idempotent slash command sync in setup_hook()."""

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
        self._synced = False
        self._bg_task: asyncio.Task[Any] | None = None
        self._register_commands()

    def _is_channel_allowed(self, interaction: discord.Interaction) -> bool:
        if not self.allowed_channel_ids or interaction.guild is None:
            return True
        return interaction.channel_id in self.allowed_channel_ids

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
                await interaction.response.send_message(
                    embed=build_setup_dashboard_embed(user, school),
                    view=SetupDashboardView(db, self.owner_id, cooldowns),
                    ephemeral=True,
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
                await interaction.response.edit_message(
                    content="✨ **已載入示例課表！** 隨時可敲 `/setup` 換成你自己的學校與課表。",
                    embed=build_timetable_embed(payload, runtime_cfg),
                    view=TimetableView(owner_id=self.owner_id, active_mode="next_school"),
                )

        class TimetableSelect(discord.ui.Select):
            def __init__(self, owner_id: str, active_mode: str = "next_school") -> None:
                self.owner_id = owner_id
                options = [
                    discord.SelectOption(
                        label=label,
                        value=val,
                        emoji=emoji,
                        description=desc,
                        default=(val == active_mode),
                    )
                    for val, label, emoji, desc in TIMETABLE_MENU_OPTIONS
                ]
                super().__init__(
                    placeholder="📋 切換課表視角（預設下一個上課天 / 本周 / 刷新）...",
                    min_values=1,
                    max_values=1,
                    options=options,
                )

            async def callback(self, select_interaction: discord.Interaction) -> None:
                if str(select_interaction.user.id) != self.owner_id:
                    await select_interaction.response.send_message(
                        "這是另一位同學的課表卡片，自己敲 `/timetable` 就能查你的課表哦！",
                        ephemeral=True,
                    )
                    return
                chosen = self.values[0]
                if chosen == "refresh":
                    wait_s = cooldowns.check_and_touch(self.owner_id, "ics_refresh", 10.0)
                    if wait_s > 0:
                        await select_interaction.response.send_message(
                            f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！",
                            ephemeral=True,
                        )
                        return

                await select_interaction.response.defer()
                payload, runtime_cfg = await asyncio.to_thread(
                    build_user_schedule_payload,
                    db,
                    self.owner_id,
                    mode=chosen,
                    custom="",
                    now_dt=get_local_now(),
                )
                embed = build_timetable_embed(payload, runtime_cfg)
                next_active = "next_school" if chosen == "refresh" else chosen
                await select_interaction.edit_original_response(
                    embed=embed,
                    view=TimetableView(owner_id=self.owner_id, active_mode=next_active),
                )

        class TimetableView(discord.ui.View):
            def __init__(self, owner_id: str, active_mode: str = "next_school") -> None:
                super().__init__(timeout=900)
                self.owner_id = owner_id
                self.add_item(TimetableSelect(owner_id=owner_id, active_mode=active_mode))

            @discord.ui.button(label="🌀 颱風/校準 Day", style=discord.ButtonStyle.secondary, row=1)
            async def quick_calibrate_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
                if str(interaction.user.id) != self.owner_id:
                    await interaction.response.send_message("請自行敲 `/calibrate` 校準你自己的課表哦！", ephemeral=True)
                    return
                await interaction.response.send_modal(CalibrationModal(db, self.owner_id))

        @self.tree.command(
            name="setup",
            description="20 秒手機設定精靈：綁定校曆（官網/離線）、上傳課表 PDF、AI 轉 JSON 或輸入分享碼",
        )
        @app_commands.rename(pdf="課表pdf", json_file="json檔案", share_code="同班分享碼")
        @app_commands.describe(
            pdf="可選：直接上傳學校班別課表 PDF（上限 2 MB，零 AI 費用自動識別選修）",
            json_file="可選：上傳由免費 AI 轉好的課表 .json 檔案（上限 512 KB）",
            share_code="可選：貼上同班同學的分享碼（例如 HK-7F3K9A），10 秒套用！",
        )
        async def slash_setup(
            interaction: discord.Interaction,
            pdf: discord.Attachment | None = None,
            json_file: discord.Attachment | None = None,
            share_code: str | None = None,
        ) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return

            uid = str(interaction.user.id)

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
                        ephemeral=True,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.response.send_message(
                        f"✅ **成功套用同班分享碼 `{redeemed['code']}`！** 現在直接敲 `/timetable` 就能查課表啦！",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=True,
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
                await interaction.response.defer(ephemeral=True, thinking=True)
                raw_bytes = await pdf.read()
                parsed = await asyncio.to_thread(parse_timetable_pdf, raw_bytes)
                if not parsed["ok"]:
                    await interaction.followup.send(
                        f"⚠️ **PDF 解析未完整**：\n{parsed['error']}",
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=True,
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
                        ephemeral=True,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.followup.send(
                        f"✅ **PDF 課表匯入成功！**（識別出 `{len(tpl['grid'])}` 個循環日）{warn_txt}",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=True,
                    )
                return

            # Fast-path 3: Track B .json file upload
            if json_file is not None:
                if json_file.size > MAX_JSON_BYTES:
                    await interaction.response.send_message("⚠️ JSON 檔案過大（上限 512 KB）。", ephemeral=True)
                    return
                await interaction.response.defer(ephemeral=True, thinking=True)
                raw_txt = (await json_file.read()).decode("utf-8", errors="replace")
                parsed = parse_ai_json_timetable(raw_txt)
                if not parsed["ok"]:
                    await interaction.followup.send(f"⚠️ **JSON 匯入失敗**：{parsed['error']}", ephemeral=True)
                    return
                tpl = parsed["template"]
                _, needs_picker = apply_template_to_user(db, uid, tpl)
                if needs_picker:
                    await interaction.followup.send(
                        "✅ **JSON 課表匯入成功！** 👇 請點選你的個人選修科目：",
                        view=ElectivePickerView(db, uid, tpl, cooldowns),
                        ephemeral=True,
                    )
                else:
                    user = db.get_user(uid)
                    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
                    await interaction.followup.send(
                        "✅ **JSON 課表匯入成功！**",
                        embed=build_setup_dashboard_embed(user, school),
                        view=SetupDashboardView(db, uid, cooldowns),
                        ephemeral=True,
                    )
                return

            # Default: open private dashboard
            user = db.get_user(uid)
            school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
            await interaction.response.send_message(
                embed=build_setup_dashboard_embed(user, school),
                view=SetupDashboardView(db, uid, cooldowns),
                ephemeral=True,
            )

        @self.tree.command(
            name="timetable",
            description="即時校曆與循環課表卡片（預設下一個上課天，下拉可選今天/明天/後天/本周/刷新）",
        )
        @app_commands.rename(option="選項", custom="指定日期", private="僅自己可見")
        @app_commands.describe(
            option="下拉選擇視角（留空預設顯示「下一個上課天」）",
            custom="可選：手動輸入 Day 3、12-07 或 2027-01-05",
            private="設為 True 時只有你自己看得到（社恐友善模式）",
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
            private: bool = False,
        ) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return

            uid = str(interaction.user.id)
            mode_val = option.value if option is not None else "next_school"
            if mode_val == "refresh":
                wait_s = cooldowns.check_and_touch(uid, "ics_refresh", 10.0)
                if wait_s > 0:
                    await interaction.response.send_message(f"⏳ 剛刷新過校曆啦，請 `{wait_s}` 秒後再試！", ephemeral=True)
                    return

            await interaction.response.defer(thinking=True, ephemeral=private)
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
            await interaction.followup.send(
                embed=embed,
                view=TimetableView(owner_id=uid, active_mode=active),
                ephemeral=private,
            )

        @self.tree.command(
            name="calibrate",
            description="🌀 颱風／黑雨／特別停課後一鍵手動校準今天是 Day X（或恢復跟隨官網）",
        )
        async def slash_calibrate(interaction: discord.Interaction) -> None:
            if not self._is_channel_allowed(interaction):
                await interaction.response.send_message("此頻道未啟用課表指令。", ephemeral=True)
                return
            uid = str(interaction.user.id)
            if db.get_user(uid) is None:
                await interaction.response.send_message(
                    "你還沒有設定課表哦！請先輸入 `/setup` 完成 20 秒設定。",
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
            except Exception as err:
                print(f"⚠️ Background sync warning: {err}")
            await asyncio.sleep(6 * 3600)

    async def setup_hook(self) -> None:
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

    async def on_ready(self) -> None:
        print(f"✅ HK Cycle Timetable Bot online as {self.user}")

    async def close(self) -> None:
        if self._bg_task is not None and not self._bg_task.done():
            self._bg_task.cancel()
        await super().close()


def main() -> None:
    load_dotenv()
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
