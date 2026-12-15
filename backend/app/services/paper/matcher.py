"""Background work for paper trading, inside the FastAPI process.

- Every 60 seconds during NSE market hours (and once just after the close, to
  expire day orders) it matches every account's open orders against the
  latest quotes. Pages also match the user's own orders when they load.
- Once a session's close has settled (about 16:00 IST) it runs the daily job
  for strategy deployments and account snapshots (P2/P3). The job is safe to
  repeat; `python -m scripts.run_paper_daily` runs the same job without the
  server (for Windows Task Scheduler)."""

import asyncio
import logging

from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from app.db import SessionLocal
from app.models import PaperDeployment, PaperOrder
from app.services.paper import clock
from app.services.paper.service import LIVE, match_all

logger = logging.getLogger(__name__)
INTERVAL_SECONDS = 60
IDLE_INTERVAL_SECONDS = 300

_wake_loop: asyncio.AbstractEventLoop | None = None
_wake_event: asyncio.Event | None = None


def wake_matcher() -> None:
    """Wake an idle matcher_loop when a new paper order or deployment is created."""
    if _wake_loop is not None and _wake_event is not None:
        try:
            _wake_loop.call_soon_threadsafe(_wake_event.set)
        except RuntimeError:
            pass


def _work_status() -> tuple[bool, bool]:
    """Return (has_open_orders, has_active_deployments) using lightweight queries."""
    db = SessionLocal()
    try:
        has_orders = (
            db.scalar(select(PaperOrder.id).where(PaperOrder.status.in_(LIVE)).limit(1))
            is not None
        )
        has_deployments = (
            db.scalar(
                select(PaperDeployment.id).where(PaperDeployment.status == "ACTIVE").limit(1)
            )
            is not None
        )
        return has_orders, has_deployments
    except Exception:
        logger.exception("Could not check idle paper trading state.")
        return False, False
    finally:
        db.close()


def run_once() -> int:
    db = SessionLocal()
    try:
        return match_all(db)
    except Exception:
        db.rollback()
        logger.exception("Paper order matching failed.")
        return 0
    finally:
        db.close()


def run_daily() -> dict | None:
    from app.services.paper.deployments import run_due

    db = SessionLocal()
    try:
        return run_due(db)
    except Exception:
        db.rollback()
        logger.exception("The paper trading daily job failed.")
        return None
    finally:
        db.close()


async def matcher_loop() -> None:
    from app.services.paper.deployments import due_day

    global _wake_loop, _wake_event
    _wake_loop = asyncio.get_running_loop()
    _wake_event = asyncio.Event()
    was_open = False
    last_daily = None
    try:
        while True:
            now = clock.now_utc()
            open_now = clock.is_market_open(now)
            has_orders, has_deployments = await run_in_threadpool(_work_status)
            if has_orders and (open_now or was_open):  # run after close expires day orders
                await run_in_threadpool(run_once)
            was_open = open_now
            due = due_day(now)
            if due != last_daily:
                if has_deployments:
                    result = await run_in_threadpool(run_daily)
                    if result is not None:
                        last_daily = due
                else:
                    last_daily = due
            delay = INTERVAL_SECONDS if (open_now and has_orders) else IDLE_INTERVAL_SECONDS
            _wake_event.clear()
            try:
                await asyncio.wait_for(_wake_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    finally:
        _wake_loop = None
        _wake_event = None
