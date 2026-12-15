from __future__ import annotations

import logging
import multiprocessing
import os
from concurrent.futures import (
    Future,
    ThreadPoolExecutor,
    TimeoutError as FuturesTimeoutError,
)
from datetime import datetime
from threading import Lock, Thread
from uuid import UUID

from app.config import settings
from app.db import SessionLocal
from app.enums import ExecutionStatus
from app.exceptions.backtesting_errors import (
    build_backtest_error_payload,
    classify_backtest_error,
)
from app.services.backtesting.job_runner import BacktestJobRunner
from app.services.backtesting.job_logging import append_job_error
from app.services.executions.execution_service import ExecutionService


logger = logging.getLogger(__name__)


def _run_backtest_job(
    execution_id: UUID,
    strategy_key: str,
    strategy_config: dict | None,
    start_timestamp: datetime | None,
    end_timestamp: datetime | None,
    quantity: int,
    run_options: dict | None = None,
):
    runner = BacktestJobRunner()

    # run_options (instruments, costs) is only passed when set, so workers and
    # tests written for the original six arguments keep working.
    extra = {"run_options": run_options} if run_options else {}

    return runner.run(
        execution_id=execution_id,
        strategy_key=strategy_key,
        strategy_config=strategy_config,
        start_timestamp=start_timestamp,
        end_timestamp=end_timestamp,
        quantity=quantity,
        **extra,
    )


def _mark_execution_failed(
    execution_id: UUID,
    error_message: str,
    error_details: dict | None = None,
) -> None:
    db = SessionLocal()

    try:
        execution_service = ExecutionService(db)
        execution = execution_service.get_execution(
            execution_id=execution_id,
        )

        if execution is None:
            return

        if execution.status == ExecutionStatus.RUNNING:
            execution_service.fail_execution(
                execution=execution,
                error_message=error_message,
                error_details=error_details,
            )
    finally:
        db.close()


def _mark_execution_failed_safely(
    execution_id: UUID,
    error_message: str,
    error_details: dict | None = None,
) -> None:
    try:
        _mark_execution_failed(
            execution_id=execution_id,
            error_message=error_message,
            error_details=error_details,
        )
    except Exception:
        logger.exception(
            "Could not persist backtest failure: execution_id=%s",
            execution_id,
        )


def _resolve_execution_mode(mode: str | None) -> str:
    raw = (
        mode
        if mode is not None
        else os.environ.get("BACKTEST_EXECUTION_MODE", "process")
    )
    normalized = raw.strip().lower() or "process"
    if normalized not in ("process", "thread"):
        raise ValueError(
            f"Unsupported BACKTEST_EXECUTION_MODE: {raw!r}. "
            "Expected 'process' or 'thread'."
        )
    return normalized


def _record_worker_failure(
    *,
    execution_id: UUID,
    exc: Exception,
    error_message: str,
    context: str,
    future: Future,
) -> None:
    classification = classify_backtest_error(exc, context=context)
    logger.error(
        "Backtest worker failed: category=%s code=%s "
        "execution_id=%s context=%s error=%s",
        classification.category,
        classification.code,
        execution_id,
        context,
        error_message,
    )
    append_job_error(execution_id, error_message)
    _mark_execution_failed_safely(
        execution_id=execution_id,
        error_message=error_message,
        error_details=build_backtest_error_payload(
            exc,
            execution_id=execution_id,
            stage="worker_monitor",
            context=context,
        ),
    )
    future.set_exception(exc)


def _monitor_process(
    *,
    process: multiprocessing.Process,
    future: Future,
    execution_id: UUID,
    timeout_seconds: int,
    processes: set[multiprocessing.Process],
    process_lock: Lock,
) -> None:
    try:
        process.join(timeout_seconds)

        if process.is_alive():
            timeout_message = (
                f"Backtest execution timed out after "
                f"{timeout_seconds} seconds."
            )

            process.terminate()
            process.join(timeout=5)

            if process.is_alive():
                process.kill()
                process.join()

            _record_worker_failure(
                execution_id=execution_id,
                exc=TimeoutError(timeout_message),
                error_message=timeout_message,
                context="timeout",
                future=future,
            )
            return

        if process.exitcode != 0:
            error_message = (
                f"Backtest worker exited unexpectedly "
                f"with exit code {process.exitcode}."
            )
            _record_worker_failure(
                execution_id=execution_id,
                exc=RuntimeError(error_message),
                error_message=error_message,
                context="worker_exit",
                future=future,
            )
            return

        future.set_result(None)

    finally:
        with process_lock:
            processes.discard(process)


def _monitor_thread(
    *,
    worker_future: Future,
    future: Future,
    execution_id: UUID,
    timeout_seconds: int,
    active_threads: dict[UUID, Future],
    process_lock: Lock,
) -> None:
    try:
        try:
            worker_future.result(timeout=timeout_seconds)
        except FuturesTimeoutError:
            timeout_message = (
                f"Backtest execution timed out after "
                f"{timeout_seconds} seconds."
            )
            _record_worker_failure(
                execution_id=execution_id,
                exc=TimeoutError(timeout_message),
                error_message=timeout_message,
                context="timeout",
                future=future,
            )
            return
        except Exception as exc:
            error_message = str(exc) or type(exc).__name__
            _record_worker_failure(
                execution_id=execution_id,
                exc=exc,
                error_message=error_message,
                context="worker_exit",
                future=future,
            )
            return

        future.set_result(None)
    finally:
        with process_lock:
            active_threads.pop(execution_id, None)


class BacktestExecutor:
    """
    Job executor for backtests supporting process and thread execution modes.

    In ``process`` mode (default), each backtest owns a spawned worker process
    with hard timeout termination. In ``thread`` mode (``BACKTEST_EXECUTION_MODE=thread``),
    jobs execute in a single-worker ThreadPoolExecutor to reuse in-process
    numpy/pandas memory on constrained containers (e.g. 512 MB RAM).
    """

    def __init__(
        self,
        *,
        max_workers: int = 1,
        timeout_seconds: int | None = None,
        execution_mode: str | None = None,
    ):
        if max_workers <= 0:
            raise ValueError("max_workers must be greater than 0.")

        if timeout_seconds is None:
            timeout_seconds = settings.backtest_timeout_seconds

        if timeout_seconds <= 0:
            raise ValueError(
                "timeout_seconds must be greater than 0."
            )

        self._max_workers = max_workers
        self._timeout_seconds = timeout_seconds
        self._execution_mode = _resolve_execution_mode(execution_mode)
        self._context = (
            multiprocessing.get_context("spawn")
            if self._execution_mode == "process"
            else None
        )
        self._thread_pool = (
            ThreadPoolExecutor(
                max_workers=max_workers,
                thread_name_prefix="backtest-worker",
            )
            if self._execution_mode == "thread"
            else None
        )
        self._processes: set[multiprocessing.Process] = set()
        self._by_execution: dict[UUID, multiprocessing.Process] = {}
        self._active_threads: dict[UUID, Future] = {}
        self._monitor_threads: set[Thread] = set()
        self._process_lock = Lock()

    @property
    def execution_mode(self) -> str:
        return self._execution_mode

    def has_capacity(self) -> bool:
        """True when a new backtest can start now."""
        with self._process_lock:
            if self._execution_mode == "thread":
                return len(self._active_threads) < self._max_workers
            return len(self._processes) < self._max_workers

    def cancel(self, execution_id: UUID) -> bool:
        """Stop the worker running this execution. Returns True if one was stopped.

        The caller marks the execution CANCELLED first; the worker's own status
        changes then fail (the lifecycle forbids leaving CANCELLED), so a stopped
        or late worker can never overwrite the cancellation.
        """
        if self._execution_mode == "thread":
            with self._process_lock:
                worker_future = self._active_threads.get(execution_id)
            if worker_future is None:
                return False
            return worker_future.cancel()

        with self._process_lock:
            process = self._by_execution.pop(execution_id, None)

        if process is None or not process.is_alive():
            return False

        process.terminate()
        process.join(timeout=5)
        if process.is_alive():
            process.kill()
            process.join()
        return True

    def submit(
        self,
        *,
        execution_id: UUID,
        strategy_key: str,
        strategy_config: dict | None = None,
        start_timestamp: datetime | None = None,
        end_timestamp: datetime | None = None,
        quantity: int = 1,
        worker_target=None,
        run_options: dict | None = None,
        timeout_seconds: int | None = None,
    ) -> Future:
        """Start one job in a worker process or thread. timeout_seconds overrides
        the executor's limit for this job (validation runs take longer)."""
        if quantity <= 0:
            raise ValueError("quantity must be greater than 0.")

        target = worker_target or _run_backtest_job
        args = (
            execution_id,
            strategy_key,
            strategy_config,
            start_timestamp,
            end_timestamp,
            quantity,
        )
        kwargs = {"run_options": run_options} if run_options else {}
        effective_timeout = timeout_seconds or self._timeout_seconds

        if self._execution_mode == "thread":
            return self._submit_thread(
                execution_id=execution_id,
                target=target,
                args=args,
                kwargs=kwargs,
                timeout_seconds=effective_timeout,
            )

        return self._submit_process(
            execution_id=execution_id,
            target=target,
            args=args,
            kwargs=kwargs,
            timeout_seconds=effective_timeout,
        )

    def _submit_thread(
        self,
        *,
        execution_id: UUID,
        target,
        args: tuple,
        kwargs: dict,
        timeout_seconds: int,
    ) -> Future:
        assert self._thread_pool is not None
        future = Future()

        with self._process_lock:
            if len(self._active_threads) >= self._max_workers:
                raise RuntimeError("Backtest executor is at capacity.")
            try:
                worker_future = self._thread_pool.submit(target, *args, **kwargs)
            except Exception as exc:
                classification = classify_backtest_error(
                    exc,
                    context="worker_submission",
                )
                logger.exception(
                    "Could not start backtest worker: category=%s code=%s "
                    "execution_id=%s",
                    classification.category,
                    classification.code,
                    execution_id,
                )
                raise
            self._active_threads[execution_id] = worker_future

        monitor = Thread(
            target=_monitor_thread,
            kwargs={
                "worker_future": worker_future,
                "future": future,
                "execution_id": execution_id,
                "timeout_seconds": timeout_seconds,
                "active_threads": self._active_threads,
                "process_lock": self._process_lock,
            },
            daemon=True,
        )

        with self._process_lock:
            self._monitor_threads = {
                thread for thread in self._monitor_threads if thread.is_alive()
            }
            self._monitor_threads.add(monitor)

        monitor.start()
        return future

    def _submit_process(
        self,
        *,
        execution_id: UUID,
        target,
        args: tuple,
        kwargs: dict,
        timeout_seconds: int,
    ) -> Future:
        assert self._context is not None
        future = Future()

        process = self._context.Process(
            target=target,
            args=args,
            kwargs=kwargs,
        )

        with self._process_lock:
            if len(self._processes) >= self._max_workers:
                raise RuntimeError(
                    "Backtest executor is at capacity."
                )

            self._processes.add(process)
            self._by_execution = {
                key: value
                for key, value in self._by_execution.items()
                if value in self._processes
            }
            self._by_execution[execution_id] = process

        try:
            process.start()
        except Exception as exc:
            with self._process_lock:
                self._processes.discard(process)

            classification = classify_backtest_error(
                exc,
                context="worker_submission",
            )
            logger.exception(
                "Could not start backtest worker: category=%s code=%s "
                "execution_id=%s",
                classification.category,
                classification.code,
                execution_id,
            )
            raise

        monitor = Thread(
            target=_monitor_process,
            kwargs={
                "process": process,
                "future": future,
                "execution_id": execution_id,
                "timeout_seconds": timeout_seconds,
                "processes": self._processes,
                "process_lock": self._process_lock,
            },
            daemon=True,
        )

        with self._process_lock:
            self._monitor_threads = {
                thread for thread in self._monitor_threads if thread.is_alive()
            }
            self._monitor_threads.add(monitor)

        monitor.start()

        return future

    def shutdown(self, *, wait: bool = True):
        with self._process_lock:
            processes = list(self._processes)
            monitor_threads = list(self._monitor_threads)

        if self._execution_mode == "thread":
            if self._thread_pool is not None:
                self._thread_pool.shutdown(wait=wait, cancel_futures=not wait)

            for monitor in monitor_threads:
                if wait:
                    monitor.join()
                else:
                    monitor.join(timeout=5)

            with self._process_lock:
                self._active_threads.clear()
                self._monitor_threads = {
                    monitor
                    for monitor in self._monitor_threads
                    if monitor.is_alive()
                }
            return

        if wait:
            for monitor in monitor_threads:
                monitor.join()

            for process in processes:
                process.join()
        else:
            for process in processes:
                if process.is_alive():
                    process.terminate()

            for process in processes:
                process.join(timeout=5)

                if process.is_alive():
                    process.kill()
                    process.join()

            for monitor in monitor_threads:
                monitor.join(timeout=5)

        with self._process_lock:
            self._processes.clear()
            self._monitor_threads = {
                monitor
                for monitor in self._monitor_threads
                if monitor.is_alive()
            }
