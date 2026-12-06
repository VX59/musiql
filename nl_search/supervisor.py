"""Lifecycle of the NL-search worker process and its multiprocessing manager.

Called from the FastAPI lifespan in ``musiql/server.py``. Every function here is
best effort: a failure to start NL search must never stop the API from serving.
"""

import multiprocessing
import threading
from dataclasses import dataclass, field
from typing import Any

from loguru import logger

from settings import get_settings


@dataclass
class NLState:
    ctx: Any  # multiprocessing spawn context
    manager: Any  # multiprocessing.managers.SyncManager
    request_q: Any  # multiprocessing.Queue
    worker_proc: Any  # multiprocessing.Process
    active_jobs: dict[str, Any] = field(default_factory=dict)  # user_id -> cancel_ev
    lock: threading.Lock = field(default_factory=threading.Lock)


def _start_worker(ctx, queue_max: int):
    # Imported lazily: the worker module pulls in langchain and is only needed here.
    from nl_search.worker import run_worker

    request_q = ctx.Queue(maxsize=queue_max)
    proc = ctx.Process(
        target=run_worker, args=(request_q,), daemon=True, name="nl-search-worker"
    )
    proc.start()
    logger.info("nl-search worker started", extra={"pid": proc.pid})
    return request_q, proc


def start_nl_search(app) -> None:
    app.state.nl = None
    settings = get_settings()
    if not settings.nl_search_enabled:
        logger.info("nl-search disabled by settings")
        return

    manager = None
    try:
        ctx = multiprocessing.get_context("spawn")
        manager = ctx.Manager()
        request_q, proc = _start_worker(ctx, settings.nl_search_queue_max)
        app.state.nl = NLState(
            ctx=ctx, manager=manager, request_q=request_q, worker_proc=proc
        )
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("failed to start nl-search; /search/nl will return 503")
        if manager is not None:
            try:
                manager.shutdown()
            except Exception:  # noqa: BLE001, S110 - best effort
                pass
        app.state.nl = None


def _manager_alive(manager) -> bool:
    try:
        # Any proxy round trip fails if the manager process is gone.
        manager.Value("i", 0)
        return True
    except Exception:  # noqa: BLE001 - best effort
        return False


def ensure_worker(app) -> NLState | None:
    """Restart the manager and/or worker if they died. Returns the live state or None."""
    nl: NLState | None = getattr(app.state, "nl", None)
    if nl is None:
        return None

    settings = get_settings()
    with nl.lock:
        try:
            if not _manager_alive(nl.manager):
                logger.warning("nl-search manager is dead; restarting")
                try:
                    nl.manager.shutdown()
                except Exception:  # noqa: BLE001, S110 - best effort
                    pass
                nl.manager = nl.ctx.Manager()
                # Cancel events from the old manager are unusable now.
                nl.active_jobs.clear()

            if not nl.worker_proc.is_alive():
                logger.warning(
                    "nl-search worker is dead; restarting",
                    extra={"exitcode": nl.worker_proc.exitcode},
                )
                nl.request_q, nl.worker_proc = _start_worker(
                    nl.ctx, settings.nl_search_queue_max
                )
        except Exception:  # noqa: BLE001 - best effort
            logger.exception("failed to restart nl-search worker")
            return None
    return nl


def stop_nl_search(app) -> None:
    nl: NLState | None = getattr(app.state, "nl", None)
    if nl is None:
        return
    app.state.nl = None

    for cancel_ev in list(nl.active_jobs.values()):
        try:
            cancel_ev.set()
        except Exception:  # noqa: BLE001, S110 - best effort
            pass
    nl.active_jobs.clear()

    try:
        nl.request_q.put({"type": "shutdown"}, timeout=1)
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("could not send shutdown to nl-search worker")

    try:
        nl.worker_proc.join(5)
        if nl.worker_proc.is_alive():
            logger.warning("nl-search worker did not exit; terminating")
            nl.worker_proc.terminate()
            nl.worker_proc.join(1)
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("error stopping nl-search worker")

    try:
        nl.manager.shutdown()
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("error shutting down nl-search manager")
