"""Tag argument types for the nl-search tools, generated from the musiql-kg knowledge graph.

Each tag category becomes one tool argument typed as `list[Literal[...]] | None`, so the
JSON schema the LLM sees is an enum array and llama.cpp's grammar keeps the model from
sending a label that doesn't exist. When the graph's vocabulary changes, these follow.

Labels within a category are OR'd; how categories combine is up to each tool
(search_by_tags: `require`). List lengths are capped (`maxItems`, enforced by the
llama.cpp grammar) because the 4B model otherwise fills every slot it is offered.
`musiql_kg` is plain Python, so importing this module pulls in no torch.
"""

from typing import Annotated, Literal

from musiql_kg import load
from pydantic import Field

_kg = load()

# {category: [label, ...]} in graph file order, including broad (abstract) labels like
# "hip hop" or "rapping". Tools turn labels into stored values with `_kg.expand` before
# building SQL, so a broad label matches all of its sub-labels
# (docs/knowledge-graph.md section 5.1).
SOUND_CATEGORIES: dict[str, list[str]] = {
    c.name: _kg.labels(c.name, abstract=True) for c in _kg.sound_categories()
}
LYRIC_CATEGORIES: dict[str, list[str]] = {
    c.name: _kg.labels(c.name, abstract=True) for c in _kg.lyric_categories()
}

# Every category, sound first, in a fixed order.
ALL_CATEGORIES: list[str] = [*SOUND_CATEGORIES, *LYRIC_CATEGORIES]

_ALTERNATIVES = "; any of them may match. Only if the request implies it"
MAX_LABELS = 3  # per category
MAX_REQUIRED = 2


def _arg(labels: list[str], desc: str):
    """Optional list of at most MAX_LABELS labels; `desc` is what the LLM sees."""
    capped = Annotated[list[Literal[tuple(labels)]], Field(max_length=MAX_LABELS)]
    return Annotated[capped | None, Field(description=desc + _ALTERNATIVES)]


# Sound tags (CLAP).
Style = _arg(SOUND_CATEGORIES["style"], "Genres or styles the track sounds like")
Era = _arg(
    SOUND_CATEGORIES["era"],
    "Decade the track SOUNDS like, not its release date "
    "(use released_after/released_before for that)",
)
Vocals = _arg(SOUND_CATEGORIES["vocals"], "Vocal styles (excludes instrumentals)")
Mood = _arg(SOUND_CATEGORIES["mood"], "Moods")
Energy = _arg(SOUND_CATEGORIES["energy"], "Energy levels")
Instruments = _arg(SOUND_CATEGORIES["instruments"], "Instruments that stand out")
Drums = _arg(SOUND_CATEGORIES["drums"], "Drum and beat styles")
Production = _arg(SOUND_CATEGORIES["production"], "Production styles")

# Lyric tags (LLM over the lyrics); only tracks with lyrics can match.
Themes = _arg(LYRIC_CATEGORIES["themes"], "What the lyrics are about")
Sentiment = _arg(LYRIC_CATEGORIES["sentiment"], "Overall sentiment of the lyrics")
LyricStyle = _arg(LYRIC_CATEGORIES["lyric_style"], "How the lyrics are written")

# Which of the requested categories are must-haves (search_by_tags).
Require = Annotated[
    Annotated[list[Literal[tuple(ALL_CATEGORIES)]], Field(max_length=MAX_REQUIRED)]
    | None,
    Field(
        description="At most 2 categories that MUST match, e.g. [style] for 'dark "
        "trap' (must be trap, darker first). Every other category you give only ranks "
        "the results. Leave empty to just get the best matches"
    ),
]
