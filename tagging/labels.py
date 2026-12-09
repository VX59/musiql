"""The tag vocabulary as the tagger needs it, and the rule that turns raw scores into tags.

The vocabulary itself (categories, labels, CLAP templates, labels_version) lives in the
musiql-kg knowledge graph; see musiql-kg/README.md for how to change it and when a
change needs `python -m tagging.rescore`. Pure Python only, so it can be imported
without torch or an LLM client.
"""

import math

from musiql_kg import KnowledgeGraph, load

# Bumped in musiql-kg's meta.yaml whenever stored values or scoring inputs change.
LABELS_VERSION = load().labels_version

CLAP_MODEL = "laion/larger_clap_music_and_speech"

# exp(logit_scale_a) of CLAP_MODEL. The prototype computes shares as
# softmax(score * max(exp(logit_scale_a), 10)), so stored cosine scores plus this
# constant reproduce its shares exactly. Update it if CLAP_MODEL changes.
LOGIT_SCALE = 27.44
MIN_LOGIT_SCALE = 10.0

# Keep at most TOP_K labels per sound category, and only those whose share is at least
# RELATIVE_CUTOFF times the category's best share.
TOP_K = 3
RELATIVE_CUTOFF = 0.7

# Sound scores are stored rounded to this many decimals, and labels are always selected
# from the rounded scores, so the stored scores reproduce the stored labels exactly.
SCORE_DECIMALS = 4


def sound_vocabulary(
    kg: KnowledgeGraph | None = None,
) -> list[tuple[str, list[str], list[str], list[str]]]:
    """[(category, templates, stored values, clap texts)] for every sound category.

    Scores are keyed by stored value; CLAP embeds each clap text in every template.
    Abstract concepts are never scored, so they are left out.
    """
    kg = kg or load()
    return [
        (
            cat.name,
            list(cat.clap_templates),
            [k.stored for k in cat.concepts if k.scored],
            [k.clap_text for k in cat.concepts if k.scored],
        )
        for cat in kg.sound_categories()
    ]


def lyric_vocabulary(
    kg: KnowledgeGraph | None = None,
) -> list[tuple[str, int, list[str]]]:
    """[(category, max labels, stored values)] for every lyric category."""
    kg = kg or load()
    return [
        (cat.name, cat.max_labels, [k.stored for k in cat.concepts if k.scored])
        for cat in kg.lyric_categories()
    ]


def shares(
    scores: dict[str, float], logit_scale: float = LOGIT_SCALE
) -> dict[str, float]:
    """Softmax of one category's cosine scores, scaled as the CLAP model does."""
    scale = max(logit_scale, MIN_LOGIT_SCALE)
    top = max(scores.values())
    weights = {
        label: math.exp((score - top) * scale) for label, score in scores.items()
    }
    total = sum(weights.values())
    return {label: w / total for label, w in weights.items()}


def select_labels(
    scores: dict[str, dict[str, float]],
    instrumental: bool,
    logit_scale: float = LOGIT_SCALE,
) -> dict[str, list[str]]:
    """Turn raw sound scores ({category: {label: cosine}}) into final tags ({category: [label]}).

    Per category: take the TOP_K labels by score, then keep those whose share is at least
    RELATIVE_CUTOFF x the best share. The `vocals` category is dropped for instrumental
    tracks, since CLAP always picks a vocal style even when there are none.
    """
    kept = {}
    for name, category in scores.items():
        if (instrumental and name == "vocals") or not category:
            continue
        share = shares(category, logit_scale)
        ranked = sorted(category, key=lambda label: -category[label])[:TOP_K]
        best = share[ranked[0]]
        kept[name] = [
            label for label in ranked if share[label] >= RELATIVE_CUTOFF * best
        ]
    return kept


def round_scores(scores: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    """Round raw sound scores ({category: {label: cosine}}) to SCORE_DECIMALS for storage."""
    return {
        name: {label: round(score, SCORE_DECIMALS) for label, score in category.items()}
        for name, category in scores.items()
    }


def sound_labels(
    scores: dict[str, dict[str, float]], instrumental: bool
) -> tuple[dict[str, dict[str, float]], dict[str, list[str]]]:
    """Return (rounded scores, sound tags) with the fixed LOGIT_SCALE.

    The one place the worker and `tagging.rescore` turn fresh CLAP scores into stored
    scores and sound tags, so both produce identical results for the same embedding.
    """
    rounded = round_scores(scores)
    return rounded, select_labels(rounded, instrumental, LOGIT_SCALE)
