"""The live session runner loop (Feature 7). It runs inside the FastAPI process
(setting live_runner_enabled) or on its own: `python -m app.services.live.worker`.
Run only one of the two at a time."""

import asyncio
import logging
import time

from starlette.concurrency import run_in_threadpool

from app.services.live.runner import runner

logger = logging.getLogger(__name__)
TICK_SECONDS = 1.0
IDLE_TICK_SECONDS = 15.0

_wake_loop: asyncio.AbstractEventLoop | None = None
_wake_event: asyncio.Event | None = None


def wake_runner() -> None:
    """Wake an idle runner_loop immediately when a session starts or resumes."""
    if _wake_loop is not None and _wake_event is not None:
        try:
            _wake_loop.call_soon_threadsafe(_wake_event.set)
        except RuntimeError:
            pass


async def runner_loop() -> None:
    global _wake_loop, _wake_event
    _wake_loop = asyncio.get_running_loop()
    _wake_event = asyncio.Event()
    try:
        while True:
            try:
                processed = await run_in_threadpool(runner().tick)
            except Exception:
                logger.exception("Live runner tick failed.")
                processed = 0
            delay = TICK_SECONDS if processed > 0 else IDLE_TICK_SECONDS
            _wake_event.clear()
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    finally:
        _wake_loop = None
        _wake_event = None


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    logger.info("Live paper session runner started (Ctrl+C to stop).")
    while True:
        try:
            runner().tick()
        except Exception:
            logger.exception("Live runner tick failed.")
        time.sleep(TICK_SECONDS)


if __name__ == "__main__":
    main()
