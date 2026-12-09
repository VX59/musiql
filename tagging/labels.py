"""Label vocabulary for the audio tagging worker, and the rule that turns raw scores into tags.

Plain data and pure Python only, so it can be imported without torch or an LLM client.
Bump LABELS_VERSION whenever SOUND_LABELS or LYRIC_LABELS change; `python -m tagging.rescore`
then rewrites the sound tags from the stored embeddings.
"""

import math
import re

LABELS_VERSION = 1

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

# One category per line: "name: template | template: label, label, ...".
# Each label is scored against every template and the text embeddings averaged.
SOUND_LABELS = """\
style: {} music | a {} song: trap, drill, street rap, boom bap hip hop, melodic rap, cloud rap, lo-fi hip hop, R&B, neo soul, pop, indie pop, indie rock, classic rock, hard rock, alternative rock, funk rock, punk rock, metal, house, dubstep, synthwave, jazz, funk, folk, country, video game soundtrack, chiptune, orchestral film score
era: music that sounds like the {} | a song from the {}: 1960s, 1970s, 1980s, 1990s, 2000s, 2010s, 2020s
vocals: {} | a song with {}: hip hop rapping, aggressive shouted rapping, fast rapping, melodic auto-tuned rapping, rock singing, pop singing, soulful R&B singing, falsetto singing, a choir, spoken word
mood: a {} song | music that sounds {}: dark, menacing, aggressive, angry, sad, melancholic, nostalgic, chill, dreamy, happy, uplifting, playful, epic, triumphant, romantic, eerie, tense, confident
energy: {} music | a song with {}: very calm, laid back, moderate energy, high energy, extremely intense
instruments: music featuring {} | a song with {}: piano, electric piano, organ, electric guitar, distorted guitar, acoustic guitar, bass guitar, synthesizer, synth pads, strings, brass horns, saxophone, flute, bells, 8-bit chiptune sounds
drums: music with {} | a beat with {}: heavy 808 bass, rapid trap hi-hats, boom bap drums, live rock drums, a drum machine, breakbeat drums, ambient music without any drums
production: {} production | a {} recording: lo-fi, polished, raw, atmospheric, minimal, sample-based, live band"""

# One category per line: "name (max labels): label, label, ...".
LYRIC_LABELS = """\
themes (3): money, flexing wealth, love, heartbreak, sex, partying, drugs, violence, street life, struggle, loyalty, betrayal, success, ambition, freedom, escapism, nostalgia, faith, family, death, mental health, self-confidence
sentiment (1): positive, negative, mixed, neutral
lyric_style (2): storytelling, braggadocio, introspective, conversational, romantic, angry, celebratory, abstract"""


def parse_sound_labels(text: str) -> list[tuple[str, list[str], list[str]]]:
    """Return [(name, templates, labels)] for each non-blank line of SOUND_LABELS-format text."""
    categories = []
    for line in filter(str.strip, text.splitlines()):
        parts = [part.strip() for part in line.split(":", 2)]
        if len(parts) != 3:
            raise ValueError(
                f"labels line {line!r} should look like 'name: template | template: label, label'"
            )
        name, templates, labels = parts
        categories.append(
            (
                name,
                [t.strip() for t in templates.split("|")],
                [label.strip() for label in labels.split(",")],
            )
        )
    return categories


def parse_lyric_labels(text: str) -> list[tuple[str, int, list[str]]]:
    """Return [(name, max_items, options)] for each non-blank line of LYRIC_LABELS-format text."""
    categories = []
    for line in filter(str.strip, text.splitlines()):
        match = re.match(r"\s*(\w+)\s*\((\d+)\)\s*:(.*)", line)
        if not match:
            raise ValueError(
                f"lyric labels line {line!r} should look like 'name (max): label, label'"
            )
        name, most, labels = match.groups()
        categories.append(
            (name, int(most), [label.strip() for label in labels.split(",")])
        )
    return categories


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
