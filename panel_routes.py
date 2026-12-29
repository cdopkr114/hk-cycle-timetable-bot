"""Stable panel routing prefix with per-control uniqueness for live Discord views."""
from __future__ import annotations

from enum import StrEnum
from typing import Any

import discord


class Panel(StrEnum):
    SETUP = "setup"
    CLASS = "class"
    SHARE = "share"
    CALIBRATE = "calibrate"
    UNCONFIGURED = "unconfigured"


_PREFIX = "hk_panel:1:"


def mark_panel(view: discord.ui.View, panel: Panel) -> None:
    for item in view.children:
        if isinstance(item, (discord.ui.Button, discord.ui.Select)) and item.custom_id:
            # Preserve the random suffix so two open copies cannot steal callbacks.
            if not item.custom_id.startswith(_PREFIX):
                item.custom_id = f"{_PREFIX}{panel.value}:{item.custom_id}"


def panel_for(custom_id: str, message: Any) -> Panel:
    if custom_id.startswith(_PREFIX):
        try:
            return Panel(custom_id[len(_PREFIX):].partition(":")[0])
        except ValueError:
            return Panel.SETUP
    # Old cards predate versioned controls. Only these need a text fallback.
    embeds = getattr(message, "embeds", None) or []
    title = str(getattr(embeds[0], "title", "") or "") if embeds else ""
    content = str(getattr(message, "content", "") or "")
    if any(k in title for k in ("班別同步", "班别同步", "Class Sync", "Managed Class", "Synced Class")):
        return Panel.CLASS
    if any(k in title for k in ("分享香港", "Share HK")):
        return Panel.SHARE
    if any(k in content for k in ("校準面板", "校准面板", "Calibration Panel")):
        return Panel.CALIBRATE
    if any(k in title for k in ("尚未設定", "未完成設定", "Setup Needed", "尚未设置")):
        return Panel.UNCONFIGURED
    return Panel.SETUP
