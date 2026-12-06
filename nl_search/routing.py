"""Routing heuristic for /search/advanced (see docs/nl-search.md section 2).

Pure string checks only: no DB access, no LLM.
"""

import re

# Characters that continue a word: a prefix only matches if the next character
# is not one of these ("play" must not match "playlist", "like" not "likewise").
_WORD_CONTINUATION = r"[\w'\-]"


def _normalize(text: str) -> str:
    text = text.replace("’", "'").replace("‘", "'")
    return " ".join(text.lower().split())


def looks_like_nl(query: str, min_words: int, prefixes: list[str]) -> bool:
    """Return True when a (non-slash) query looks like a natural-language request.

    True if the query has at least ``min_words`` words, or starts with any of
    ``prefixes`` as a whole word or phrase. Case-insensitive.
    """
    normalized = _normalize(query)
    if not normalized:
        return False

    if len(normalized.split(" ")) >= min_words:
        return True

    for prefix in prefixes:
        p = _normalize(prefix)
        if not p:
            continue
        if re.match(rf"{re.escape(p)}(?!{_WORD_CONTINUATION})", normalized):
            return True

    return False
