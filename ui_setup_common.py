#!/usr/bin/env python3
"""
ui_setup_common.py
Shared lightweight UI helpers and owner-scoped base view for the /setup wizard submodules.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import traceback
import urllib.parse
from collections.abc import Awaitable, Callable
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import aiohttp
import discord

from db import CooldownManager, TimetableDB
from profile_guard import StaleProfileError, current_profile, editor_context, timetable_revision
from i18n import normalize_lang, to_zh_hans, tr
from ui_embeds import build_setup_dashboard_embed

_UI_LOGGER = logging.getLogger(__name__)


def error_location(error: BaseException) -> str:
    """Keep useful locations without printing exception messages, input or local variables."""
    frames = [
        f"{os.path.basename(frame.f_code.co_filename)}:{line} {frame.f_code.co_name}"
        for frame, line in traceback.walk_tb(error.__traceback__)
    ]
    return " -> ".join(frames[-6:])


async def reject_stale_edit(interaction: discord.Interaction, lang: str) -> None:
    await interaction.response.send_message(
        tr(lang, "⚠️ 課表或校曆已變更，請從 `/setup` 重新打開編輯頁。",
           "⚠️ Your timetable or calendar has changed. Reopen the editor from `/setup`."),
        ephemeral=True,
    )


def resolve_locale_lang(interaction: Any) -> str:
    """Map Discord interaction.locale (e.g. 'en-US', 'zh-CN', 'zh-TW') to zh-Hant / zh-Hans / en."""
    raw = str(getattr(interaction, "locale", "") or "").strip().lower()
    if raw.startswith("en"):
        return "en"
    if raw in ("zh-cn", "zh_cn", "zh-sg", "zh_sg", "zh-hans"):
        return "zh-Hans"
    return "zh-Hant"


async def handle_ui_error(
    db: TimetableDB | None,
    interaction: discord.Interaction | Any,
    error: Exception,
    *,
    source: str = "UI",
) -> str:
    """
    Sanitized UI error handler: logs traceback with a short tracking ID to stderr/logging
    and sends a friendly localized error message without leaking raw Python details.
    """
    err_id = f"ERR-{secrets.token_hex(2).upper()}"
    _UI_LOGGER.error(
        "[%s] %s failed (%s) %s",
        err_id,
        source,
        type(error).__name__,
        error_location(error),
    )
    lang = "zh-Hant"
    try:
        uid = str(getattr(getattr(interaction, "user", None), "id", "") or "")
        user = db.get_user(uid) if (db is not None and uid) else None
        if user and user.get("language"):
            lang = normalize_lang(user["language"])
        else:
            lang = resolve_locale_lang(interaction)
    except Exception:
        lang = resolve_locale_lang(interaction)

    msg = tr(
        lang,
        f"⚠️ 操作時發生暫時性錯誤（追蹤碼 `{err_id}`），請稍後重試或重新輸入 `/setup`／`/timetable`！",
        f"⚠️ Something went wrong (Ref `{err_id}`). Please try again or run `/setup` / `/timetable`!",
    )
    is_ephemeral = not is_bot_dm(interaction)
    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=is_ephemeral)
        else:
            await interaction.response.send_message(msg, ephemeral=is_ephemeral)
    except Exception:
        pass
    return err_id


def is_bot_dm(interaction: Any) -> bool:
    """
    Return True when an interaction runs inside a 1-on-1 DM with the bot
    (as opposed to a server or group DM/private channel).
    Handles discord.py 2.7.1 unset AppCommandContext() and unit test mocks safely.
    """
    ctx = getattr(interaction, "context", None)
    if ctx is not None:
        if hasattr(ctx, "dm_channel"):
            all_three = all(hasattr(ctx, f) for f in ("guild", "dm_channel", "private_channel"))
            if all_three and not any(bool(getattr(ctx, f, False)) for f in ("guild", "dm_channel", "private_channel")):
                pass  # Unset discord.py AppCommandContext() — fall through to guild/channel check
            else:
                return bool(getattr(ctx, "dm_channel", False))
        ctx_name = str(getattr(ctx, "name", "") or "").lower()
        if ctx_name in ("bot_dm", "dm"):
            return True
        if ctx_name in ("guild", "private_channel"):
            return False
    if getattr(interaction, "guild", None) is not None or getattr(interaction, "guild_id", None) is not None:
        return False
    ch_type = getattr(getattr(interaction, "channel", None), "type", None)
    return ch_type in (None, discord.ChannelType.private)


def clamp_content(text: str | None, limit: int = 2000) -> str:
    """Safely clamp Discord message content to <= 2000 characters."""
    s = str(text or "")
    if len(s) <= limit:
        return s
    return s[: max(0, limit - 1)] + "…"


async def edit_or_send_modal_response(
    interaction: Any,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    """Edit the triggering message when present; otherwise send a safe ephemeral/DM reply."""
    safe_content = clamp_content(content) if content is not None else None
    is_ephemeral = not is_bot_dm(interaction)
    has_msg = getattr(interaction, "message", None) is not None or not isinstance(interaction, discord.Interaction)
    if has_msg:
        try:
            await interaction.response.edit_message(content=safe_content, embed=embed, view=view)
            return
        except (discord.HTTPException, TypeError, AttributeError):
            pass
    kwargs: dict[str, Any] = {"ephemeral": is_ephemeral}
    if safe_content is not None:
        kwargs["content"] = safe_content
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view
    is_done_fn = getattr(interaction.response, "is_done", None)
    already_done = bool(is_done_fn()) if callable(is_done_fn) else False
    if already_done:
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


def _sanitize_share_url(raw_url: str, *, max_length: int = 512) -> str:
    """Return a Discord-safe https:// URL within Discord's 512-char button URL ceiling, or '' if invalid."""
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


def build_bot_share_links(client_id: str | int | None = None) -> dict[str, str]:
    """Build official Discord User Install & Guild Invite URLs (with optional env override)."""
    custom_url = _sanitize_share_url(os.getenv("BOT_SHARE_URL") or "")
    raw_id = str(client_id or os.getenv("BOT_APPLICATION_ID") or "").strip()
    app_id = raw_id if raw_id.isdigit() else ""

    user_install_url = (
        f"https://discord.com/oauth2/authorize?client_id={app_id}&integration_type=1&scope=applications.commands"
        if app_id
        else custom_url
    )
    guild_invite_url = (
        f"https://discord.com/oauth2/authorize?client_id={app_id}&integration_type=0&scope=bot%20applications.commands"
        if app_id
        else custom_url
    )
    universal_url = custom_url or (
        f"https://discord.com/oauth2/authorize?client_id={app_id}" if app_id else ""
    )
    return {
        "app_id": app_id,
        "universal_url": universal_url,
        "user_install_url": user_install_url,
        "guild_invite_url": guild_invite_url,
    }


def resolve_interaction_client_id(interaction: discord.Interaction | Any) -> str:
    """Safely read the running Discord bot's application_id / user.id from an interaction."""
    client = getattr(interaction, "client", None)
    if client is None:
        return ""
    app_id = getattr(client, "application_id", None)
    if app_id:
        return str(app_id)
    bot_user = getattr(client, "user", None)
    if bot_user is not None and getattr(bot_user, "id", None):
        return str(bot_user.id)
    return ""


def build_share_bot_payload(
    *,
    lang: str = "zh-Hant",
    client_id: str | int | None = None,
    public_card: bool = False,
) -> tuple[str, discord.Embed, dict[str, str]]:
    """Build copy-ready share text, Embed card, and install URLs for sharing this Bot."""
    norm = normalize_lang(lang)
    links = build_bot_share_links(client_id)
    share_url = links["universal_url"] or links["user_install_url"]
    base_copy = tr(
        norm,
        "📅 推薦一個超好用的香港中小學課表 Discord 機器人（免電腦、20 秒手機上手）！\n"
        "支援小學固定週、中學循環周 Day 1–N、單雙周、壓縮時間表、颱風校準、每晚私訊提醒、同班 10 秒分享碼，並支援繁／簡／英三語及全港 170+ 校官方校曆庫！",
        "📅 Check out this free HK Primary & Secondary School Timetable Discord Bot (20s mobile setup)!\n"
        "Supports Primary Fixed Mon–Fri, Cycle Days 1–N, Odd/Even weeks, compressed timetables, typhoon calibration, nightly DM reminders, 10s class share codes & trilingual UI:",
    )
    url_line = f"\n👉 {share_url}" if share_url else ""
    if len(base_copy) + len(url_line) > 2000:
        fallback_url = links["user_install_url"]
        url_line = f"\n👉 {fallback_url}" if (fallback_url and len(base_copy) + len(fallback_url) + 4 <= 2000) else ""
    copy_text = f"{base_copy}{url_line}"

    desc_lines = [
        tr(
            norm,
            "專為香港中小學生而設、零收費、免電腦、全程手機 20 秒完成設定的開源課表機器人：",
            "A free, open-source Discord timetable bot built for Hong Kong primary & secondary students (20s mobile setup):",
        ),
        tr(
            norm,
            "• 🏫 **全學制校曆**：小學固定週 / 中學循環周 `Day 1–N` / 單雙周 / 全港 170+ 校官方校曆庫",
            "• 🏫 **All HK Calendars**: Primary Mon–Fri / Cycle `Day 1–N` / Odd-Even / 170+ HK Schools Directory",
        ),
        tr(
            norm,
            "• 📄 **20 秒匯入**：手機直傳課表 PDF、免費 AI 轉 JSON，或同班 10 秒分享碼 `HK-XXXXXX`",
            "• 📄 **20s Import**: Upload PDF on mobile, free AI JSON prompt, or 10s classmate share code `HK-XXXXXX`",
        ),
        tr(
            norm,
            "• ⏱️ **實時課表卡片**：現正上課高亮、下一節跑班課室倒數、壓縮時間表自動切換、每晚私訊提醒",
            "• ⏱️ **Live Cards**: Active period highlight, next-class room countdown, compressed schedules & nightly DMs",
        ),
        tr(
            norm,
            "• 🌐 **全鏈路三語**：繁體中文 / 简体中文 / English 一鍵切換，支援 Discord 個人直裝（免加群）",
            "• 🌐 **Full Trilingual**: Traditional / Simplified / English + Discord User Install (works in any chat)",
        ),
    ]
    if not public_card:
        desc_lines.append(
            tr(
                norm,
                "\n💡 **長按上方純文字 → 複製文字** 即可貼到 WhatsApp／IG／Discord 傳給同學，或點下方按鈕 1 秒安裝／發到本頻道安利！",
                "\n💡 **Long-press the text above → Copy Text** to share on WhatsApp/IG/Discord, or use the buttons below to install or post to this channel!",
            )
        )
    else:
        desc_lines.append(
            tr(
                norm,
                "\n👇 點下方 **「➕ 個人直裝」** 加到自己的 Discord 帳號（私訊／任何群都用到），裝完敲 `/setup` 20 秒就搞定！",
                "\n👇 Tap **`➕ Add to My Apps`** to install to your Discord account, then run `/setup` to get started in 20 seconds!",
            )
        )

    embed = discord.Embed(
        title=tr(norm, "📣 分享香港中小學課表機器人", "📣 Share HK School Timetable Bot"),
        description="\n".join(desc_lines),
        color=0x5865F2,
    )
    embed.set_footer(
        text=tr(
            norm,
            "🔒 開源免費 · 僅儲存必要課表設定 · 絕不讀取聊天記錄",
            "🔒 Free & Open-Source · Minimal data · Zero chat logging",
        )
    )
    return ("" if public_card else copy_text), embed, links


def _user_lang(db: TimetableDB, user_id: str, *, fallback_lang: str | None = None) -> str:
    user = db.get_user(str(user_id))
    return normalize_lang((user or {}).get("language") or fallback_lang)


def _dashboard_for_user(
    db: TimetableDB,
    user_id: str,
    *,
    lang_override: str | None = None,
) -> tuple[discord.Embed, dict[str, Any] | None]:
    user = db.get_user(user_id)
    school = db.get_school(user["school_key"]) if (user and user.get("school_key")) else None
    return build_setup_dashboard_embed(user, school, lang_override=lang_override), user


@dataclass(frozen=True, slots=True)
class SetupDependencies:
    """Services and return destinations for a single setup flow."""

    make_view: Callable[..., Any]
    dashboard_view: Callable[..., discord.ui.View]
    timetable_view: Callable[..., discord.ui.View]
    local_now: Callable[[], datetime]
    pdf_parser: Callable[[bytes], dict[str, Any]]
    discover: Callable[[str], dict[str, Any]]
    refresh: Callable[..., dict[str, Any]]


class _SetupNavigation:
    """Public views supply these dependencies before constructing controls."""

    setup: SetupDependencies

    def _open(self, view: type, *args: Any, **kwargs: Any) -> Any:
        """Propagate the same dependencies to child forms and menus."""
        return self.setup.make_view(view, *args, setup=self.setup, **kwargs)


class _OwnerScopedModal(_SetupNavigation, discord.ui.Modal):
    """Expire abandoned forms and check ownership before dispatching on_submit."""
    user_id: str

    def __init__(self, *, title: str) -> None:
        super().__init__(title=title, timeout=1800)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) == str(self.user_id):
            return True
        await interaction.response.send_message(
            tr(resolve_locale_lang(interaction), "這份表單屬於其他同學，請自行重新開啟。",
               "This form belongs to another user. Please open your own."),
            ephemeral=True,
        )
        return False


class _ProfileChangeModal(_OwnerScopedModal):
    def __init__(self, *, title: str, db: TimetableDB, user_id: str) -> None:
        super().__init__(title=title)
        self.db = db
        self.user_id = str(user_id)
        self._revision = timetable_revision(db.get_user(user_id))

    def _apply_if_current(self, action: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
        with current_profile(self.db, self.user_id, self._revision):
            return action(self.db, self.user_id, *args, **kwargs)


ATTACHMENT_TIMEOUT_SECONDS = 30


async def read_attachment(
    interaction: discord.Interaction, attachment: discord.Attachment, lang: str,
    *, retry_view: Callable[[], discord.ui.View] | None = None,
) -> bytes | None:
    """Finish deferred uploads on timeout or download failure. Preserve cancellation."""
    try:
        return await asyncio.wait_for(attachment.read(), timeout=ATTACHMENT_TIMEOUT_SECONDS)
    except asyncio.TimeoutError:
        message = tr(lang, "⚠️ 檔案下載逾時，請稍後再試。", "⚠️ Download timed out. Please try again.")
    except (discord.HTTPException, aiohttp.ClientError, OSError):
        message = tr(lang, "⚠️ 無法下載檔案，請重新選擇檔案再試。",
                     "⚠️ Download failed. Please attach the file and try again.")
    kwargs: dict[str, Any] = {"content": message}
    if retry_view is not None:
        kwargs["view"] = retry_view()
    try:
        await interaction.edit_original_response(**kwargs)
    except discord.HTTPException:
        await interaction.followup.send(ephemeral=not is_bot_dm(interaction), **kwargs)
    return None


async def decode_json_attachment(interaction: discord.Interaction, data: bytes, lang: str) -> str | None:
    """Reject malformed text before an import silently saves replacement characters."""
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        message = tr(lang, "⚠️ 無法讀取檔案，請另存為 UTF-8 編碼的 JSON 後重新上傳。",
                     "⚠️ Please save the JSON file as UTF-8 and upload it again.")
        try:
            await interaction.edit_original_response(content=message)
        except discord.HTTPException:
            await interaction.followup.send(content=message, ephemeral=not is_bot_dm(interaction))
        return None


_HANDLED_INTERACTION_IDS: deque[int] = deque(maxlen=256)


def mark_interaction_handled(interaction: Any) -> None:
    """Record that a component interaction was already claimed by an active view callback."""
    try:
        setattr(interaction, "_hktt_handled", True)
    except Exception:
        pass
    iid = getattr(interaction, "id", None)
    if isinstance(iid, int):
        _HANDLED_INTERACTION_IDS.append(iid)


def is_interaction_handled(interaction: Any) -> bool:
    if getattr(interaction, "_hktt_handled", False):
        return True
    iid = getattr(interaction, "id", None)
    return isinstance(iid, int) and iid in _HANDLED_INTERACTION_IDS


class _OneShotConfirmation(_SetupNavigation, discord.ui.View):
    """Claim the first owner action before any response I/O, including cancellation."""

    def __init__(self, db: TimetableDB, cooldowns: CooldownManager, user_id: str) -> None:
        super().__init__(timeout=120)
        self.db = db
        self.cooldowns = cooldowns
        self.user_id = str(user_id)
        self.lang = _user_lang(db, self.user_id)
        self._claimed = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            await interaction.response.send_message(
                tr(self.lang, "只有本人可以確認或取消此操作。", "Only the owner can confirm or cancel this."),
                ephemeral=True,
            )
            return False
        return True

    async def _claim(self, interaction: discord.Interaction) -> bool:
        if not await self.interaction_check(interaction):
            return False
        if self._claimed or self.is_finished():
            await interaction.response.send_message(
                tr(self.lang, "此確認已失效，請重新開啟。", "This confirmation has expired. Please reopen it."),
                ephemeral=True,
            )
            return False
        self._claimed = True
        mark_interaction_handled(interaction)
        self.stop()
        return True


class _ActionConfirmation(_OneShotConfirmation):
    """Run a captured operation only once, without re-reading Discord inputs."""

    def __init__(
        self, owner: Any, label: str, action: Callable[[discord.Interaction], Awaitable[None]],
        *, deferred: bool = False,
    ) -> None:
        super().__init__(owner.db, owner.cooldowns, owner.user_id)
        self.setup = owner.setup
        self.action = action
        self.deferred = deferred
        self.cancel.label = tr(self.lang, "取消", "Cancel")
        self.confirm.label = label

    @discord.ui.button(style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        embed, _ = _dashboard_for_user(self.db, self.user_id)
        await interaction.response.edit_message(
            content=tr(self.lang, "已取消，沒有變更。", "Cancelled. No changes were made."),
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, setup=self.setup),
        )

    @discord.ui.button(style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        if not await self._claim(interaction):
            return
        if self.deferred:
            await interaction.response.defer()
        await self.action(interaction)

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source="ActionConfirmation")


def validate_calendar_dates(
    holidays: list[dict[str, str]], exams: list[dict[str, str]], lang: str,
) -> None:
    """Check all ranges, including the tail hidden by Discord's input limit."""
    for holiday in holidays:
        day = holiday["start"]
        label = holiday.get("label", "").strip()
        if (re.search(r"考[試试]|[期中末月模大]考|測驗|测验|\b(?:exams?|tests?|examinations?)\b", label, re.I)
                and not re.search(r"考(?:試|试)?後假|考(?:試|试)?后假|post[- ]exam (?:break|holiday)", label, re.I)):
            raise ValueError(tr(
                lang, f"{day} 的假期名稱似乎是考試。建曆時日期後只填「考試」，編輯時請移至考試欄。若確為假期，請標「假期」。",
                f"{day} looks like an exam. Use just 'Exam' after the date on setup, or move it to Exam Dates when editing. For time off use 'Holiday'."))
        for exam in exams:
            if day <= exam["end"] and exam["start"] <= holiday["end"]:
                overlap = max(day, exam["start"])
                raise ValueError(tr(lang, f"{overlap} 同時是考試和假期。請核對學校通告，只保留一種。",
                                    f"Exam and holiday overlap on {overlap}. Check the school notice and keep only one."))


def safe_label(value: Any) -> str:
    return discord.utils.escape_markdown(discord.utils.escape_mentions(
        " ".join(str(value or "—").split())[:64]))


def class_calendar_hint(user: dict[str, Any], lang: str) -> str:
    if user.get("school_key"):
        return ""
    return tr(lang, "\n📅 班別未綁定校曆，請管理員綁定後推送。可先在 `/timetable` 查 `Day 1`。",
              "\n📅 No calendar. Ask the manager to link one and push an update. Try `Day 1` in `/timetable`.")


async def preview_class_invite(
    owner: Any, interaction: discord.Interaction, lang: str,
    join: Callable[[discord.Interaction, str, tuple[str, int] | None], Awaitable[None]],
    *, class_only: bool = False,
) -> bool:
    """A forwarded invite cannot silently subscribe someone. Resolve the name locally."""
    text = owner.code_input.value.strip()
    code = text.splitlines()[-1].strip().upper() if text else ""
    if code.startswith("CAL-"):
        await interaction.response.send_message(
            tr(lang, "這是校曆編號，請到 `/setup` → 校曆設定 → 校曆庫 → 搜尋校曆庫。",
               "Calendar ID. Use `/setup` → Calendar → Cal Lib → Search."), ephemeral=True)
        return True
    if class_only and code.startswith("HK-"):
        await interaction.response.send_message(
            tr(lang, "這是一次複製課表的分享碼。請到 `/setup` → 輸分享碼（已有課表先點「分享更多」）。",
               "One-time timetable copy. Open `/setup` → Enter Code (under More if you have a timetable)."),
            ephemeral=True)
        return True
    if not (text.startswith("📅 HKTT CLASS") or text.upper().startswith("CLS-")):
        return False
    codes = re.findall(r"\b(?:HK|CLS|CAL)-[A-Z0-9]{6}\b", text.upper(), re.ASCII)
    if len(codes) != 1 or (not text.startswith("📅 HKTT CLASS") and text.upper() != code):
        await interaction.response.send_message(
            tr(lang, "請只貼上一個班別加入碼或一段完整邀請。",
               "Paste a single code or one complete HKTT invitation."), ephemeral=True)
        return True
    cls = owner.db.get_managed_class_by_join_code(code) if codes == [code] and code.startswith("CLS-") else None
    if not cls:
        await interaction.response.send_message(
            tr(lang, "邀請無效或已過期，請向管理員索取最新邀請。", "Invalid or expired invitation. Ask for a new one."),
            ephemeral=True,
        )
        return True
    name = safe_label((cls.get("template") or {}).get("class_name"))
    user = owner.db.get_user(owner.user_id) or {}
    old = safe_label(user.get("class_name"))
    school = owner.db.get_school(user["school_key"]) if user.get("school_key") else None
    before = safe_label((school or {}).get("name"))
    after = safe_label(cls.get("school_name")) if cls.get("school_key") else "—"
    change = tr(lang, f"班別 {old} → {name}\n校曆 {before} → {after}",
                f"Class {old} → {name}\nCalendar {before} → {after}")
    if not cls.get("school_key"):
        change += tr(lang, "\n⚠️ 班別沒有校曆。加入會解除原校曆，暫時無法按日期查課。",
                     "\n⚠️ Joining removes any existing calendar. Date lookup will be unavailable.")
    expected = (cls["class_id"], cls["version"])

    async def accept(click: discord.Interaction) -> None:
        await join(click, code, expected)

    view = _ActionConfirmation(owner, tr(lang, "確認加入同步", "Join and sync"), accept)
    view.cancel.label = tr(lang, "取消", "Cancel")
    await edit_or_send_modal_response(
        interaction,
        content=change + "\n" + tr(lang, f"🏫 加入 **{name}**（v{cls['version']}）？將取代現有課表和原班同步，持續接收課表及校準更新。",
                   f"🏫 Join **{name}** (v{cls['version']})? This replaces your timetable and current class sync. Future timetable and calibration updates sync automatically."),
        embed=None, view=view,
    )
    return True


async def apply_or_confirm_exit(
    owner: Any, interaction: discord.Interaction, target: str,
    action: Callable[[discord.Interaction], Awaitable[None]], *, deferred: bool = False,
) -> None:
    """Preview a member's loss of sync. Each action keeps its original atomic revision check."""
    user = owner.db.get_user(owner.user_id) or {}
    class_id = user.get("managed_class_id")
    group = owner.db.get_managed_class(class_id) if class_id else None
    if not group or str(group["manager_user_id"]) == owner.user_id:
        await action(interaction)
        return
    lang = _user_lang(owner.db, owner.user_id)
    current = user.get("class_name") or class_id
    target = discord.utils.escape_markdown(discord.utils.escape_mentions(str(target)[:80]))
    current = discord.utils.escape_markdown(discord.utils.escape_mentions(str(current)[:80]))
    respond = _finish_deferred_response if deferred else edit_or_send_modal_response
    await respond(
        interaction,
        content=tr(
            lang,
            f"⚠️ 你正在同步 **{current}**。套用 **{target}** 將退出原班同步，停止接收原班課表及停課校準。"
            "如要重新加入，需使用有效加入碼。確定繼續嗎？",
            f"⚠️ Applying **{target}** will leave **{current}** and stop its timetable and suspension updates. "
            "You will need a valid code to rejoin. Continue?",
        ),
        view=_ActionConfirmation(owner, tr(lang, "退出同步並套用", "Leave sync and apply"), action, deferred=deferred),
    )


class _OwnerScopedSubMenu(_SetupNavigation, discord.ui.View):
    def __init__(
        self,
        db: TimetableDB,
        cooldowns: CooldownManager | None,
        user_id: str,
    ) -> None:
        super().__init__(timeout=1800)
        self.db = db
        self.cooldowns = cooldowns or CooldownManager()
        self.user_id = str(user_id)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if str(interaction.user.id) != self.user_id:
            lang = _user_lang(
                self.db,
                str(interaction.user.id),
                fallback_lang=resolve_locale_lang(interaction),
            )
            await interaction.response.send_message(
                tr(
                    lang,
                    "這是另一位同學的私人設定精靈，請自行輸入 `/setup` 開啟哦！",
                    "This setup wizard belongs to another user. Run `/setup` to open yours!",
                ),
                ephemeral=True,
            )
            return False
        return True

    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item[Any]) -> None:
        await handle_ui_error(self.db, interaction, error, source=type(self).__name__)

    async def _go_home(self, interaction: discord.Interaction) -> None:
        lang_override = getattr(self, "lang", None)
        embed, _ = _dashboard_for_user(self.db, self.user_id, lang_override=lang_override)
        await interaction.response.edit_message(
            content=None,
            embed=embed,
            view=self.setup.dashboard_view(self.db, self.user_id, self.cooldowns, lang_override=lang_override, setup=self.setup),
        )


async def _finish_deferred_response(
    interaction: discord.Interaction,
    *,
    content: str | None = None,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
) -> None:
    """Complete a deferred interaction in-place, falling back to followup on HTTPException."""
    safe_content = clamp_content(content) if content is not None else None
    try:
        await interaction.edit_original_response(content=safe_content, embed=embed, view=view)
    except discord.HTTPException:
        kwargs: dict[str, Any] = {
            "content": safe_content or "",
            "ephemeral": not is_bot_dm(interaction),
        }
        if embed is not None:
            kwargs["embed"] = embed
        if view is not None:
            kwargs["view"] = view
        await interaction.followup.send(**kwargs)


def _localize_modal_err(err_msg: str, lang: str) -> str:
    s = str(err_msg or "")
    norm = normalize_lang(lang)
    if norm == "en":
        if "超過 180 天" in s:
            return "Date range exceeds 180 days — please check the year."
        if "日期區間" in s:
            return "Invalid date range (use `YYYY-MM-DD..YYYY-MM-DD`)."
        if "未能識別日期格式" in s:
            return "Unrecognized date format (use `YYYY-MM-DD` or `YYYY-MM-DD..YYYY-MM-DD`)."
        if "單雙周" in s or "Week A" in s and any("\u4e00" <= ch <= "\u9fff" for ch in s):
            return "Please enter `Week A`, `Week B`, `Odd`, or `Even`."
        if any("\u4e00" <= ch <= "\u9fff" for ch in s):
            return "Invalid input format. Please use `YYYY-MM-DD` (or `YYYY-MM-DD..YYYY-MM-DD`) and valid day numbers."
        return s
    if norm == "zh-Hans":
        return to_zh_hans(s)
    return s
