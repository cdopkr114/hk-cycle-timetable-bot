"""Periodic calendar maintenance, log rotation and reminder scheduling."""
from __future__ import annotations

import asyncio
import os
import shutil
import sys
import time
import discord
from pathlib import Path
from db import TimetableDB
from schedule_engine import sync_school_calendar
from ui_setup_common import error_location
from dataclasses import dataclass
from collections.abc import Callable, Awaitable


LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB cap (rotates in-place safely for systemd O_APPEND)


def rotate_log_file_if_needed(
    log_path: Path | str | None = None,
    *,
    max_bytes: int = LOG_MAX_BYTES,
) -> bool:
    """Copy oversized bot.log to bot.log.1 and truncate in-place (with symlink guard and 0600 perms)."""
    target = Path(log_path) if log_path is not None else (Path(__file__).resolve().parents[1] / "bot.log")
    try:
        if target.is_symlink() or not target.exists() or target.stat().st_size <= max_bytes:
            return False
        backup = target.with_name(f"{target.name}.1")
        if backup.is_symlink():
            return False
        shutil.copyfile(target, backup)
        try:
            os.chmod(backup, 0o600)
        except OSError:
            pass
        with open(target, "r+b") as fh:
            fh.truncate(0)
        try:
            os.chmod(target, 0o600)
        except OSError:
            pass
        return True
    except OSError:
        return False


@dataclass
class CalendarMaintenance:
    client: discord.Client
    db: TimetableDB
    last_backup_ts: float
    last_maint_ts: float = 0.0

    async def run(self) -> None:
        await self.client.wait_until_ready()
        while not self.client.is_closed():
            try:
                schools = await asyncio.to_thread(self.db.list_active_ics_schools)
                for sch in schools:
                    if self.client.is_closed():
                        break
                    try:
                        await asyncio.to_thread(sync_school_calendar, self.db, sch["school_key"], force=False)
                    except Exception as sch_err:
                        print(
                            f"⚠️ Background sync warning ({type(sch_err).__name__}) {error_location(sch_err)}",
                            file=sys.stderr,
                        )
                    await asyncio.sleep(2)
            except Exception as err:
                print(f"⚠️ Background sync list warning ({type(err).__name__}) {error_location(err)}", file=sys.stderr)

            # Daily maintenance isolated from per-school sync so backups & pruning run reliably
            now_ts = time.time()
            if now_ts - self.last_maint_ts >= 24 * 3600:
                try:
                    await asyncio.to_thread(self.db.prune_expired_share_codes)
                    await asyncio.to_thread(rotate_log_file_if_needed)
                    self.last_maint_ts = now_ts
                except Exception as maint_err:
                    print(f"⚠️ Daily maintenance warning ({type(maint_err).__name__}) {error_location(maint_err)}", file=sys.stderr)
            if now_ts - self.last_backup_ts >= 24 * 3600:
                try:
                    await asyncio.to_thread(self.db.backup_to)
                    self.last_backup_ts = now_ts
                except Exception as bk_err:
                    print(f"⚠️ Daily backup warning ({type(bk_err).__name__}) {error_location(bk_err)}", file=sys.stderr)
            await asyncio.sleep(6 * 3600)

async def nightly_dm_push_loop(client: discord.Client, dispatch: Callable[[], Awaitable[dict[str, int]]]) -> None:
    await client.wait_until_ready()
    while not client.is_closed():
        try:
            await dispatch()
        except Exception as err:
            print(f"⚠️ Nightly DM scheduler warning ({type(err).__name__}) {error_location(err)}", file=sys.stderr)
        await asyncio.sleep(60)
