"""Process signal and gateway lifetime."""
from __future__ import annotations

import asyncio
import signal
import discord
from typing import Any


def run_client(client: discord.Client, token: str) -> None:
    """Keep signal handling and shutdown on the same event loop as the gateway."""
    async def _runner() -> None:
        loop = asyncio.get_running_loop()
        stop_tasks: list[asyncio.Task[Any]] = []

        def _handle_sigterm() -> None:
            if not client.is_closed():
                stop_tasks.append(loop.create_task(client.close()))

        try:
            loop.add_signal_handler(signal.SIGTERM, _handle_sigterm)
        except NotImplementedError:
            pass
        try:
            async with client:
                await client.start(token)
        finally:
            for t in stop_tasks:
                if not t.done():
                    try:
                        await t
                    except Exception:
                        pass

    try:
        asyncio.run(_runner())
    except KeyboardInterrupt:
        pass
