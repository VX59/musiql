"""Best-effort writer for the nl_search_log table (docs/nl-search.md section 7.5)."""

from collections.abc import Iterable

from loguru import logger
from musiql_kg import load as load_kg

from database.models import NLSearchLog
from nl_search.context import JobContext


async def write_search_log(
    ctx: JobContext,
    *,
    status: str,
    error_code: str | None = None,
    reason: str | None = None,
    result_uris: Iterable[str] = (),
    rejected: list | None = None,
    llm_calls: int | None = None,
    elapsed_ms: int,
    model: str,
    prompt_version: str,
) -> None:
    """Insert one NLSearchLog row for a finished job. Never raises (except cancellation)."""
    try:
        row = NLSearchLog(
            job_id=ctx.job_id,
            user_id=ctx.user_id,
            query=ctx.query,
            trigger=ctx.trigger,
            status=status,
            error_code=error_code,
            reason=reason,
            result_uris=[str(u) for u in result_uris],
            rejected=rejected,
            trace=list(ctx.trace),
            llm_calls=llm_calls,
            elapsed_ms=int(elapsed_ms),
            model=model,
            prompt_version=prompt_version,
            kg_version=load_kg().version,
        )
        async with ctx.session_maker() as session:
            session.add(row)
            await session.commit()
    except Exception:  # noqa: BLE001 - logging must never fail the job
        logger.exception(f"nl_search: failed to write search log for job {ctx.job_id}")
