"""Audio tagging worker: claims untagged tracks, tags them with CLAP + lyrics, writes `tags`.

Run with `python -m tagging.worker` (loop) or `python -m tagging.worker --once` (tag one
track and exit). See docs/audio-tagging-service.md §4 (pipeline) and §5 (JSON, failures).

Queue semantics (the queue is the `music_repository.tags` column):
- Main pass: the oldest-`created` row with `tags IS NULL` is claimed with
  FOR UPDATE SKIP LOCKED and processed inside that same transaction; the embedding upsert
  and the tags UPDATE commit together.
- On any exception the transaction is rolled back and, in a new transaction, the row is
  re-locked and given {"status": "failed", "error": ..., "attempts": n}, where n is the
  previous failed attempts + 1.
- Idle retry pass (only when no `tags IS NULL` rows are left), each row at most once per pass:
  * rows with status "failed" and attempts < MAX_ATTEMPTS re-run the full pipeline;
  * rows with lyrics.status "llm_failed" and lyrics.attempts < MAX_ATTEMPTS re-run only
    the lyrics lookup + LLM, patching `lyrics` and the lyric keys of `labels` (sound
    scores and the embedding are kept). lyrics.attempts counts LLM failures where the
    server answered (bad HTTP status / bad output). If the LLM server is unreachable the
    attempt is not counted and the rest of the llm_failed pass is skipped until the next
    idle cycle, so an outage neither burns retries nor hot-loops.
"""

import argparse
import asyncio
import signal
from dataclasses import dataclass
from datetime import datetime, timezone

import numpy as np
import requests
from loguru import logger
from sqlalchemy import Integer, and_, cast, select, update
from sqlalchemy.dialects.postgresql import insert

from boto3_tools import get_S3
from database.db import get_session
from database.models import (
    Albums,
    Artists,
    MusiqlRepository,
    RecordArtistAssociation,
    TrackEmbeddings,
)
from settings import get_settings
from tagging import clap
from tagging.labels import (
    CLAP_MODEL,
    LABELS_VERSION,
    LOGIT_SCALE,
    LYRIC_LABELS,
    parse_lyric_labels,
    select_labels,
)
from tagging.lyrics import LLMError, LyricsResult, find_lyrics, lyric_tags

TAGS_VERSION = 1
MAX_ATTEMPTS = 3
SCORE_DECIMALS = 4
MAX_ERROR_CHARS = 500
LYRIC_KEYS = [name for name, _, _ in parse_lyric_labels(LYRIC_LABELS)]
AUDIO_EXTENSIONS = (
    ".wav",
    ".mp3",
)  # the scraper writes .wav; .mp3 is the legacy format


@dataclass
class TrackMeta:
    uri: str
    title: str
    artists: list[str]
    album: str | None
    duration_ms: int | None

    @property
    def duration_s(self) -> float | None:
        return self.duration_ms / 1000 if self.duration_ms else None


@dataclass
class LyricsOutcome:
    """lyrics block of the tags JSON plus the lyric labels to merge into `labels`."""

    block: dict
    labels: dict[str, list[str]]


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _error_text(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:MAX_ERROR_CHARS]


def _llm_unreachable(e: LLMError) -> bool:
    """True if the LLM server never answered (connection refused, timeout)."""
    return isinstance(e.__cause__, (requests.ConnectionError, requests.Timeout))


# --- I/O helpers -----------------------------------------------------------------------


async def fetch_meta(session, uri: str) -> TrackMeta:
    """Title, artists, album and duration; the same joins as GET /track/{uri}."""
    row = (
        await session.execute(
            select(MusiqlRepository, Albums.album_name)
            .outerjoin(Albums, Albums.uri == MusiqlRepository.album_uri)
            .where(MusiqlRepository.uri == uri)
        )
    ).first()
    if row is None:
        raise LookupError(f"record {uri} not found")
    artists = (
        (
            await session.execute(
                select(Artists.artist_name)
                .join(
                    RecordArtistAssociation,
                    RecordArtistAssociation.artist_uri == Artists.uri,
                )
                .where(RecordArtistAssociation.record_uri == uri)
            )
        )
        .scalars()
        .all()
    )
    record, album = row
    return TrackMeta(uri, record.title, list(artists), album, record.duration_ms)


def download_audio(uri: str) -> bytes:
    """Read musiql_dump/<uri>.wav from S3, falling back to .mp3 (blocking)."""
    s3 = get_S3()
    for ext in AUDIO_EXTENSIONS:
        key = f"musiql_dump/{uri}{ext}"
        try:
            body = s3.pull_obj_stream(key)
        except KeyError:
            continue
        try:
            return body.read()
        finally:
            body.close()
    raise FileNotFoundError(f"no audio for {uri} (tried {', '.join(AUDIO_EXTENSIONS)})")


def embed_and_score(data: bytes, label_embeddings) -> tuple[np.ndarray, dict]:
    """CPU-bound: decode audio, embed, and score against the sound labels (blocking)."""
    embedding = clap.embed_audio(clap.load_audio(data))
    scores = clap.score(embedding, label_embeddings)
    scores = {
        cat: {label: round(s, SCORE_DECIMALS) for label, s in labels.items()}
        for cat, labels in scores.items()
    }
    return embedding, scores


def lyrics_outcome(meta: TrackMeta, prev_attempts: int = 0) -> LyricsOutcome:
    """LRCLIB lookup, then LLM lyric tags when lyrics were found (blocking).

    requests.RequestException from LRCLIB propagates (the caller records a failure);
    LLMError becomes lyrics.status "llm_failed".
    """
    settings = get_settings()
    artist = meta.artists[0] if meta.artists else None
    found: LyricsResult = find_lyrics(meta.title, artist, meta.album, meta.duration_s)
    block = {
        "status": found.status,
        "source": found.source,
        "model": settings.llm_model,
        "labels_version": LABELS_VERSION,
    }
    if found.status != "found":
        return LyricsOutcome(block, {})
    try:
        tags = lyric_tags(found.text, settings.llm_api_url, settings.llm_model)
    except LLMError as e:
        attempts = prev_attempts + (0 if _llm_unreachable(e) else 1)
        logger.warning(f"tagger: LLM failed for {meta.uri} (attempts={attempts}): {e}")
        block.update(status="llm_failed", error=_error_text(e), attempts=attempts)
        return LyricsOutcome(block, {})
    return LyricsOutcome(block, {k: v for k, v in tags.items() if v})


def build_tags(scores: dict, lyrics: LyricsOutcome) -> dict:
    """Assemble the §5 tags JSON from rounded sound scores and the lyrics outcome."""
    instrumental = lyrics.block["status"] == "instrumental"
    labels = select_labels(scores, instrumental=instrumental, logit_scale=LOGIT_SCALE)
    labels.update(lyrics.labels)
    return {
        "version": TAGS_VERSION,
        "status": "done",
        "tagged_at": _now(),
        "labels": labels,
        "sound": {
            "model": CLAP_MODEL,
            "labels_version": LABELS_VERSION,
            "scores": scores,
        },
        "lyrics": lyrics.block,
    }


async def run_pipeline(meta: TrackMeta, label_embeddings) -> tuple[dict, np.ndarray]:
    """Audio and lyrics in parallel threads; returns (tags JSON, unit embedding)."""

    async def sound():
        data = await asyncio.to_thread(download_audio, meta.uri)
        return await asyncio.to_thread(embed_and_score, data, label_embeddings)

    (embedding, scores), lyrics = await asyncio.gather(
        sound(), asyncio.to_thread(lyrics_outcome, meta)
    )
    return build_tags(scores, lyrics), embedding


# --- DB transactions -------------------------------------------------------------------


def _failed_retryable():
    return and_(
        MusiqlRepository.tags["status"].astext == "failed",
        cast(MusiqlRepository.tags["attempts"].astext, Integer) < MAX_ATTEMPTS,
    )


def _llm_retryable():
    return and_(
        MusiqlRepository.tags["status"].astext == "done",
        MusiqlRepository.tags[("lyrics", "status")].astext == "llm_failed",
        cast(MusiqlRepository.tags[("lyrics", "attempts")].astext, Integer)
        < MAX_ATTEMPTS,
    )


def _claim(condition, exclude: set[str] = frozenset()):
    stmt = (
        select(MusiqlRepository.uri, MusiqlRepository.tags)
        .where(condition)
        .order_by(MusiqlRepository.created)
        .limit(1)
        .with_for_update(skip_locked=True, of=MusiqlRepository)
    )
    if exclude:
        stmt = stmt.where(MusiqlRepository.uri.notin_(exclude))
    return stmt


class Worker:
    def __init__(self):
        self.settings = get_settings()
        self.session_maker = get_session()
        self.stop = asyncio.Event()
        self.label_embeddings = None

    async def load(self):
        logger.info(f"tagger: loading {CLAP_MODEL}")
        model, _ = await asyncio.to_thread(clap.load_model)
        self.label_embeddings = await asyncio.to_thread(clap.embed_labels)
        actual = clap.logit_scale(model)
        if abs(actual - LOGIT_SCALE) > 0.05:
            logger.warning(
                f"tagger: model logit scale {actual:.2f} != labels.LOGIT_SCALE {LOGIT_SCALE}"
            )
        logger.info("tagger: model and label embeddings ready")

    async def tag_next(self, condition, exclude: set[str] = frozenset()) -> str | None:
        """Claim one row matching `condition` and run the full pipeline on it.

        Returns the claimed uri (tagged or marked failed), or None if nothing matched.
        """
        uri = None
        try:
            async with self.session_maker() as session, session.begin():
                row = (await session.execute(_claim(condition, exclude))).first()
                if row is None:
                    return None
                uri = row.uri
                logger.info(f"tagger: tagging {uri}")
                meta = await fetch_meta(session, uri)
                tags, embedding = await run_pipeline(meta, self.label_embeddings)
                ins = insert(TrackEmbeddings).values(
                    uri=uri, embedding=embedding.tolist()
                )
                await session.execute(
                    ins.on_conflict_do_update(
                        index_elements=[TrackEmbeddings.uri],
                        set_={"embedding": ins.excluded.embedding},
                    )
                )
                await session.execute(
                    update(MusiqlRepository)
                    .where(MusiqlRepository.uri == uri)
                    .values(tags=tags)
                )
            logger.info(
                f"tagger: tagged {uri} lyrics={tags['lyrics']['status']} labels={tags['labels']}"
            )
        except Exception as e:
            if uri is None:
                raise  # failed before claiming anything (e.g. DB down)
            logger.exception(f"tagger: failed to tag {uri}")
            await self.mark_failed(uri, e)
        return uri

    async def mark_failed(self, uri: str, error: BaseException):
        """Write {"status": "failed"} in a fresh transaction, re-locking the row."""
        async with self.session_maker() as session, session.begin():
            row = (await session.execute(_claim(MusiqlRepository.uri == uri))).first()
            if row is None:
                logger.warning(f"tagger: {uri} locked or gone; failure not recorded")
                return
            prev = row.tags or {}
            if prev and prev.get("status") != "failed":
                logger.warning(
                    f"tagger: {uri} was tagged meanwhile; failure not recorded"
                )
                return
            attempts = int(prev.get("attempts", 0)) + 1
            await session.execute(
                update(MusiqlRepository)
                .where(MusiqlRepository.uri == uri)
                .values(
                    tags={
                        "status": "failed",
                        "error": _error_text(error),
                        "attempts": attempts,
                    }
                )
            )
        logger.info(f"tagger: marked {uri} failed (attempts={attempts})")

    async def retry_lyrics(self, exclude: set[str]) -> tuple[str | None, bool]:
        """Re-run lyrics + LLM for one llm_failed row; keep sound scores and embedding.

        Returns (uri or None, keep_going). keep_going is False when the LLM server or
        LRCLIB is unreachable, so the rest of the pass waits for the next idle cycle.
        """
        async with self.session_maker() as session, session.begin():
            row = (await session.execute(_claim(_llm_retryable(), exclude))).first()
            if row is None:
                return None, False
            uri, tags = row.uri, dict(row.tags)
            logger.info(f"tagger: retrying lyrics for {uri}")
            prev_attempts = int(tags["lyrics"].get("attempts", 0))
            meta = await fetch_meta(session, uri)
            try:
                lyrics = await asyncio.to_thread(lyrics_outcome, meta, prev_attempts)
            except requests.RequestException as e:
                logger.warning(f"tagger: LRCLIB failed for {uri}: {e}")
                return uri, False
            block = lyrics.block
            if block["status"] == "llm_failed" and block["attempts"] == prev_attempts:
                return uri, False  # LLM unreachable: nothing to write, stop this pass
            instrumental = block["status"] == "instrumental"
            labels = select_labels(
                tags["sound"]["scores"],
                instrumental=instrumental,
                logit_scale=LOGIT_SCALE,
            )
            labels.update(lyrics.labels)
            tags.update(labels=labels, lyrics=block)
            await session.execute(
                update(MusiqlRepository)
                .where(MusiqlRepository.uri == uri)
                .values(tags=tags)
            )
        logger.info(f"tagger: lyrics for {uri} now {block['status']}")
        return uri, True

    async def retry_pass(self):
        """Idle-time retries; each row is tried at most once per pass."""
        tried: set[str] = set()
        while not self.stop.is_set():
            uri = await self.tag_next(_failed_retryable(), tried)
            if uri is None:
                break
            tried.add(uri)
        tried = set()
        while not self.stop.is_set():
            uri, keep_going = await self.retry_lyrics(tried)
            if uri is None or not keep_going:
                break
            tried.add(uri)

    async def run(self, once: bool = False):
        await self.load()
        if once:
            uri = await self.tag_next(MusiqlRepository.tags.is_(None))
            logger.info(
                f"tagger: --once processed {uri or 'nothing (no untagged rows)'}"
            )
            return
        while not self.stop.is_set():
            try:
                if await self.tag_next(MusiqlRepository.tags.is_(None)):
                    continue
                await self.retry_pass()
            except Exception:  # noqa: BLE001 - e.g. DB down; back off and retry
                logger.exception("tagger: loop error")
            try:
                await asyncio.wait_for(
                    self.stop.wait(), timeout=self.settings.tagger_poll_seconds
                )
            except asyncio.TimeoutError:
                pass
        logger.info("tagger: stopped")


def main():
    parser = argparse.ArgumentParser(description="musiql audio tagging worker")
    parser.add_argument(
        "--once", action="store_true", help="tag a single untagged track and exit"
    )
    args = parser.parse_args()

    async def _run():
        worker = Worker()
        if not args.once:
            loop = asyncio.get_running_loop()
            for sig in (signal.SIGTERM, signal.SIGINT):
                # Finish the current track, then exit.
                loop.add_signal_handler(sig, worker.stop.set)
        await worker.run(once=args.once)

    asyncio.run(_run())


if __name__ == "__main__":
    main()
