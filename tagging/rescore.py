"""Re-score sound tags from stored CLAP embeddings, without downloading any audio.

Run after a musiql-kg change that bumped labels_version (musiql-kg/README.md):

    python -m tagging.rescore [--dry-run]

Embeds the label text once, then for every tagged track (tags->>'status' = 'done') with a
row in track_embeddings: recomputes tags.sound.scores from the stored vector, sets
tags.sound.labels_version, and recomputes the sound categories of tags.labels. Lyric label
keys (themes, sentiment, lyric_style, ...) are kept as they are. Tracks whose embedding was
made by a different CLAP model are skipped, since their vectors are not comparable.
"""

import argparse
import asyncio
import copy
import sys

import numpy as np
from sqlalchemy import select, update

from database.db import get_session
from database.models import MusiqlRepository, TrackEmbeddings
from tagging import clap
from tagging.labels import CLAP_MODEL, LABELS_VERSION, sound_labels

BATCH_SIZE = 100


def rescore_tags(
    tags: dict,
    embedding,
    label_embeddings: dict[str, tuple[list[str], np.ndarray]],
) -> dict:
    """Return a new tags dict with sound scores and sound labels recomputed from `embedding`.

    Scores are rounded and labels selected with the fixed labels.LOGIT_SCALE, exactly as
    the worker does (tagging.labels.sound_labels). Label keys that are neither a current
    sound category nor a previous one (i.e. the lyric categories) are preserved. The input dict is not modified.
    """
    new = copy.deepcopy(tags)
    vector = np.asarray(embedding, dtype=np.float32)
    instrumental = (new.get("lyrics") or {}).get("status") == "instrumental"
    scores, labels_from_sound = sound_labels(
        clap.score(vector, label_embeddings), instrumental
    )

    sound = new.setdefault("sound", {})
    old_sound_categories = set((sound.get("scores") or {}).keys())
    sound["model"] = sound.get("model") or CLAP_MODEL
    sound["labels_version"] = LABELS_VERSION
    sound["scores"] = scores

    dropped = old_sound_categories | set(label_embeddings)
    labels = {
        key: value
        for key, value in (new.get("labels") or {}).items()
        if key not in dropped
    }
    labels.update(labels_from_sound)
    new["labels"] = labels
    return new


async def rescore(dry_run: bool = False) -> None:
    label_embeddings = clap.embed_labels()

    session_maker = get_session()
    async with session_maker() as session:
        rows = (
            await session.execute(
                select(
                    MusiqlRepository.uri,
                    MusiqlRepository.tags,
                    TrackEmbeddings.embedding,
                )
                .join(TrackEmbeddings, TrackEmbeddings.uri == MusiqlRepository.uri)
                .where(MusiqlRepository.tags["status"].astext == "done")
                .order_by(MusiqlRepository.uri)
            )
        ).all()

    print(f"{len(rows)} tagged tracks with embeddings")
    updated = skipped = labels_changed = conflicts = 0
    pending: list[tuple[str, dict, dict]] = []

    async def flush() -> None:
        nonlocal updated, conflicts
        if dry_run or not pending:
            pending.clear()
            return
        async with session_maker() as session:
            for uri, old_tags, tags in pending:
                # Only write if tags are unchanged since they were read, so a concurrent
                # worker update (e.g. a lyrics retry) is never overwritten.
                result = await session.execute(
                    update(MusiqlRepository)
                    .where(
                        MusiqlRepository.uri == uri,
                        MusiqlRepository.tags == old_tags,
                    )
                    .values(tags=tags)
                )
                if result.rowcount == 0:
                    print(
                        f"warning: {uri} changed meanwhile; not rescored",
                        file=sys.stderr,
                    )
                    updated -= 1
                    conflicts += 1
            await session.commit()
        pending.clear()

    for uri, tags, embedding in rows:
        model = (tags.get("sound") or {}).get("model")
        if model != CLAP_MODEL:
            print(
                f"warning: skipping {uri}: embedding from {model!r}, not {CLAP_MODEL!r}",
                file=sys.stderr,
            )
            skipped += 1
            continue
        new_tags = rescore_tags(tags, embedding, label_embeddings)
        if new_tags.get("labels") != tags.get("labels"):
            labels_changed += 1
        pending.append((uri, tags, new_tags))
        updated += 1
        if len(pending) >= BATCH_SIZE:
            await flush()
    await flush()

    verb = "would rescore" if dry_run else "rescored"
    print(
        f"{verb} {updated} tracks ({labels_changed} with changed labels), "
        f"skipped {skipped} from another CLAP model"
        + (f", {conflicts} changed meanwhile (re-run to retry)" if conflicts else "")
    )


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Re-score sound tags from stored CLAP embeddings."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="compute and report how many tracks would change, but write nothing",
    )
    args = parser.parse_args()
    asyncio.run(rescore(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
