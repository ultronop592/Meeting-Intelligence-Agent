"""Lets sync pipeline nodes (run in worker threads) reach the main asyncio loop."""

import asyncio
from contextvars import ContextVar

MAIN_LOOP: ContextVar[asyncio.AbstractEventLoop | None] = ContextVar("main_loop", default=None)


def get_main_loop() -> asyncio.AbstractEventLoop | None:
    loop = MAIN_LOOP.get()
    return loop if loop and loop.is_running() else None
