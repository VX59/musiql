"""NL search worker process.

Started by the API lifespan with a ``spawn`` multiprocessing context, so everything
here must be importable from a fresh interpreter and must not rely on parent state.
See docs/nl-search.md sections 4-5.
"""

import asyncio
import multiprocessing
import queue
import sys

from loguru import logger

from nl_search.context import JobContext

CANCEL_POLL_S = 0.25
REQUEST_POLL_S = 1.0
SHUTDOWN_GRACE_S = 3.0

# Errors raised by manager proxies (job_q / cancel_ev) when the manager process is gone.
PROXY_ERRORS = (EOFError, BrokenPipeError, ConnectionError, OSError)


def run_worker(request_q) -> None:
    """Spawn target: configure logging and run the job loop until shutdown."""
    logger.remove()
    logger.add(
        sys.stderr,
        level="INFO",
        format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | nl-worker | {message}",
        backtrace=False,
        diagnose=False,
    )
    logger.info("NL search worker starting")
    try:
        asyncio.run(main(request_q))
    except KeyboardInterrupt:
        pass
    logger.info("NL search worker stopped")


def _parent_alive() -> bool:
    parent = multiprocessing.parent_process()
    return parent is None or parent.is_alive()


async def main(request_q) -> None:
    from settings import get_settings

    settings = get_settings()
    semaphore = asyncio.Semaphore(max(1, settings.nl_search_concurrency))
    running: set[asyncio.Task] = set()

    while True:
        try:
            msg = await asyncio.to_thread(request_q.get, True, REQUEST_POLL_S)
        except queue.Empty:
            if not _parent_alive():
                logger.warning("Parent process is gone; NL search worker exiting")
                break
            continue
        except PROXY_ERRORS as e:
            logger.error(f"request_q is broken ({e!r}); NL search worker exiting")
            break

        msg_type = msg.get("type") if isinstance(msg, dict) else None
        if msg_type == "shutdown":
            logger.info("Shutdown requested")
            break
        if msg_type != "submit":
            logger.warning(f"Ignoring unknown worker message: {msg!r}")
            continue

        if await _is_cancelled(msg["cancel_ev"]):
            logger.info(f"Job {msg['job_id']} cancelled before start; skipping")
            _emit(msg["job_q"], msg["job_id"], "cancelled", {"job_id": msg["job_id"]})
            continue

        task = asyncio.create_task(
            handle_job(msg, semaphore), name=f"nl-job-{msg['job_id']}"
        )
        running.add(task)
        task.add_done_callback(running.discard)

    if running:
        logger.info(f"Cancelling {len(running)} running NL search job(s)")
        for task in list(running):
            task.cancel()
        await asyncio.wait(list(running), timeout=SHUTDOWN_GRACE_S)


def _emit(job_q, job_id: str, event: str, data: dict) -> None:
    try:
        job_q.put({"event": event, "data": data})
    except PROXY_ERRORS as e:
        logger.warning(f"Job {job_id}: could not emit '{event}' ({e!r})")


async def _is_cancelled(cancel_ev) -> bool:
    try:
        return await asyncio.to_thread(cancel_ev.is_set)
    except PROXY_ERRORS as e:
        # Manager is gone: nobody can read this job's events, so stop working on it.
        logger.warning(f"cancel_ev unreachable ({e!r}); treating job as cancelled")
        return True


async def _watch_cancel(cancel_ev, task: asyncio.Task) -> None:
    while not task.done():
        if await _is_cancelled(cancel_ev):
            task.cancel()
            return
        await asyncio.sleep(CANCEL_POLL_S)


async def _run(ctx: JobContext, cancel_ev, semaphore: asyncio.Semaphore) -> None:
    async with semaphore:
        if await _is_cancelled(cancel_ev):
            raise asyncio.CancelledError()

        from nl_search.agent import run_job

        await run_job(ctx)


async def handle_job(msg: dict, semaphore: asyncio.Semaphore) -> None:
    from database.db import get_session

    job_id: str = msg["job_id"]
    job_q = msg["job_q"]
    cancel_ev = msg["cancel_ev"]

    ctx = JobContext(
        job_id=job_id,
        user_id=msg["user_id"],
        access_level=msg["access_level"],
        query=msg["query"],
        trigger=msg.get("trigger", "explicit"),
        scope=msg.get("scope", "all"),
        session_maker=get_session(),
        emit=lambda event, data: _emit(job_q, job_id, event, data),
    )
    if ctx.scope != "all":
        # nl_search_log has no scope column; the trace carries it.
        ctx.trace.append({"step": "scope", "scope": ctx.scope})

    # The watcher runs while the job waits on the semaphore too, so queued jobs can be cancelled.
    job = asyncio.create_task(_run(ctx, cancel_ev, semaphore), name=f"nl-run-{job_id}")
    watcher = asyncio.create_task(
        _watch_cancel(cancel_ev, job), name=f"nl-watch-{job_id}"
    )
    try:
        await job
    except asyncio.CancelledError:
        # Superseded, disconnected, or worker shutdown. run_job emits nothing on cancel.
        logger.info(f"Job {job_id} cancelled")
        _emit(job_q, job_id, "cancelled", {"job_id": job_id})
    except Exception as e:  # noqa: BLE001 - any agent failure becomes an "internal" error event
        logger.exception(f"Job {job_id} failed")
        _emit(
            job_q,
            job_id,
            "error",
            {
                "job_id": job_id,
                "code": "internal",
                "message": str(e),
                "trace": ctx.trace,
            },
        )
    finally:
        watcher.cancel()
        if not job.done():
            job.cancel()
