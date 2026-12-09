import asyncio
import json
import queue
import time
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from loguru import logger
from pydantic import BaseModel, Field
from sqlalchemy.future import select
from sqlalchemy.orm import sessionmaker

from authtoken_api import get_current_user
from database.db import get_session
from database.models import Users
from nl_search.supervisor import ensure_worker
from utility import make_uri

nl_search_router = APIRouter()

TERMINAL_EVENTS = ("result", "error", "cancelled")
PROXY_ERRORS = (EOFError, BrokenPipeError, ConnectionError)


class NLSearchPayload(BaseModel):
    query: str = Field(..., min_length=1, max_length=500)
    # "play" and "queue" (from /play, /queue) want songs in play order; every
    # other trigger only lists them.
    trigger: Literal["query_shape", "no_match", "ask_instead", "play", "queue"] = (
        "ask_instead"
    )
    # "history" (from /history) limits every result to tracks the user has
    # played and is the only way the agent sees listening history.
    scope: Literal["all", "history"] = "all"


def sse(name: str, data: dict) -> str:
    return f"event: {name}\ndata: {json.dumps(data, default=str)}\n\n"


def _set_quietly(cancel_ev) -> None:
    try:
        cancel_ev.set()
    except Exception:  # noqa: BLE001, S110 - best effort
        pass


def _internal_error(job_id: str, message: str) -> str:
    return sse(
        "error", {"job_id": job_id, "code": "internal", "message": message, "trace": []}
    )


def _unavailable(detail: str) -> HTTPException:
    return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=detail)


@nl_search_router.post("/search/nl", response_model=None)
async def nl_search(
    payload: NLSearchPayload,
    request: Request,
    session_maker: sessionmaker = Depends(get_session),  # noqa: B008
    user_id: str = Depends(get_current_user),
):
    async with session_maker() as session:
        access_level = (
            await session.execute(
                select(Users.access_level).where(Users.uri == user_id)
            )
        ).scalar_one_or_none()
    if access_level is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail="unknown user"
        )

    if getattr(request.app.state, "nl", None) is None:
        raise _unavailable("natural-language search is unavailable")
    nl = await asyncio.to_thread(ensure_worker, request.app)
    if nl is None:
        raise _unavailable("natural-language search is unavailable")

    # Same-pod supersede: cancel this user's previous job, if any.
    with nl.lock:
        old_ev = nl.active_jobs.get(user_id)
    if old_ev is not None:
        await asyncio.to_thread(_set_quietly, old_ev)

    try:
        job_q = await asyncio.to_thread(nl.manager.Queue)
        cancel_ev = await asyncio.to_thread(nl.manager.Event)
    except Exception:  # noqa: BLE001 - best effort
        logger.exception("nl-search manager unavailable")
        raise _unavailable("natural-language search is unavailable")

    job_id = make_uri()
    request_q = nl.request_q
    worker_proc = nl.worker_proc
    # Jobs waiting ahead of this one (read before our put, so it excludes us).
    try:
        position = request_q.qsize()
    except NotImplementedError:  # not available on macOS
        position = 0
    try:
        request_q.put_nowait(
            {
                "type": "submit",
                "job_id": job_id,
                "user_id": user_id,
                "access_level": access_level,
                "query": payload.query,
                "trigger": payload.trigger,
                "scope": payload.scope,
                "submitted_at": time.time(),
                "job_q": job_q,
                "cancel_ev": cancel_ev,
            }
        )
    except queue.Full:
        raise _unavailable("natural-language search is busy, try again shortly")

    with nl.lock:
        nl.active_jobs[user_id] = cancel_ev

    logger.info(
        "nl-search job submitted",
        extra={
            "job_id": job_id,
            "user_id": user_id,
            "trigger": payload.trigger,
            "scope": payload.scope,
        },
    )

    async def event_stream():
        terminal = False
        try:
            yield sse("queued", {"job_id": job_id, "position": position})
            while True:
                try:
                    evt = await asyncio.to_thread(job_q.get, True, 1.0)
                except queue.Empty:
                    if await request.is_disconnected():
                        break
                    if not worker_proc.is_alive():
                        terminal = True
                        yield _internal_error(job_id, "search worker stopped")
                        break
                    continue
                except PROXY_ERRORS:
                    logger.exception(
                        "nl-search job queue broken", extra={"job_id": job_id}
                    )
                    terminal = True
                    yield _internal_error(job_id, "lost connection to search worker")
                    break

                name = evt.get("event")
                yield sse(name, evt.get("data") or {})
                if name in TERMINAL_EVENTS:
                    terminal = True
                    break
        except asyncio.CancelledError:
            # Client disconnected mid-stream.
            _set_quietly(cancel_ev)
            raise
        finally:
            if not terminal:
                _set_quietly(cancel_ev)
            with nl.lock:
                if nl.active_jobs.get(user_id) is cancel_ev:
                    del nl.active_jobs[user_id]

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
