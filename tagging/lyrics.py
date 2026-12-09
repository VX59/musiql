"""Lyrics for the audio tagging worker: LRCLIB lookup, then LLM lyric tags.

Synchronous (requests); the worker runs these via asyncio.to_thread.
Lyrics text is never stored, only the tags derived from it.
"""

import json
import re
from dataclasses import dataclass
from typing import Literal

import requests
from musiql_kg import KnowledgeGraph

from tagging.labels import lyric_vocabulary

LRCLIB = "https://lrclib.net/api"
LRCLIB_HEADERS = {"User-Agent": "musiql-tagger"}
LRCLIB_TIMEOUT = (5, 30)  # (connect, read) seconds
LLM_TIMEOUT = (5, 180)

SYSTEM_PROMPT = (
    "You tag song lyrics for a music search engine. Pick the labels that best describe "
    "what the lyrics are about and how they are written. Choose fewer labels rather than weak ones."
)

_LRC_TIMESTAMP = re.compile(r"^\s*(\[\d+:\d+(?:\.\d+)?\]\s*)+", re.MULTILINE)


class LLMError(RuntimeError):
    """The LLM server failed or returned something unparseable; record lyrics status llm_failed."""


@dataclass
class LyricsResult:
    status: Literal["found", "instrumental", "not_found"]
    text: str = ""
    source: str | None = None  # e.g. "lrclib:10014429"


def _lyrics_from_hit(hit: dict | None) -> LyricsResult:
    if not hit:
        return LyricsResult("not_found")
    source = f"lrclib:{hit['id']}" if hit.get("id") is not None else "lrclib"
    if hit.get("instrumental"):
        return LyricsResult("instrumental", "", source)
    text = (hit.get("plainLyrics") or "").strip()
    if not text:
        # Some entries only carry time-synced lyrics; strip the [mm:ss.xx] stamps.
        text = _LRC_TIMESTAMP.sub("", hit.get("syncedLyrics") or "").strip()
    if not text:
        return LyricsResult("not_found")
    return LyricsResult("found", text, source)


def find_lyrics(
    title: str,
    artist: str | None,
    album: str | None = None,
    duration_s: float | None = None,
) -> LyricsResult:
    """Look up lyrics on LRCLIB: /api/get (exact match), falling back to /api/search.

    `artist` should be the track's first artist. A 404 from /api/get means "no exact
    match" and triggers the search fallback; other HTTP and network errors raise
    (requests.RequestException) so the caller can record a failure.
    """
    params = {"track_name": title, "artist_name": artist or ""}
    exact = dict(params, album_name=album or "")
    if duration_s:
        exact["duration"] = round(duration_s)

    r = requests.get(
        f"{LRCLIB}/get", params=exact, headers=LRCLIB_HEADERS, timeout=LRCLIB_TIMEOUT
    )
    if r.status_code != 404:
        r.raise_for_status()
        return _lyrics_from_hit(r.json())

    r = requests.get(
        f"{LRCLIB}/search",
        params=params,
        headers=LRCLIB_HEADERS,
        timeout=LRCLIB_TIMEOUT,
    )
    r.raise_for_status()
    hits = r.json()
    return _lyrics_from_hit(hits[0] if hits else None)


def chat_completions_url(llm_api_url: str) -> str:
    """Accept either a base URL (…/v1) or the full …/chat/completions endpoint, as nl_search does."""
    return (
        llm_api_url.rstrip("/").removesuffix("/chat/completions") + "/chat/completions"
    )


def lyric_schema(categories: list[tuple[str, int, list[str]]]) -> dict:
    """JSON schema restricting each category to its vocabulary.

    llama.cpp needs "type" on every array item (untyped items crashed the server), and
    every array needs maxItems or Qwen3 repeats labels until it runs out of tokens.
    """
    return {
        "type": "object",
        "required": [name for name, _, _ in categories],
        "properties": {
            name: {
                "type": "array",
                "items": {"type": "string", "enum": options},
                "maxItems": most,
            }
            for name, most, options in categories
        },
    }


def lyric_tags(
    text: str, llm_api_url: str, llm_model: str, kg: KnowledgeGraph | None = None
) -> dict[str, list[str]]:
    """Ask the llama.cpp server to tag lyrics; returns {category: [label, ...]}.

    Results are deduplicated, limited to the vocabulary and to each category's max.
    Raises LLMError on any HTTP, network or parse failure.
    """
    categories = lyric_vocabulary(kg)
    payload = {
        "model": llm_model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": text},
        ],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "lyric_tags", "schema": lyric_schema(categories)},
        },
        "chat_template_kwargs": {"enable_thinking": False},
        "temperature": 0,
        "max_tokens": 300,
    }
    try:
        r = requests.post(
            chat_completions_url(llm_api_url), json=payload, timeout=LLM_TIMEOUT
        )
        r.raise_for_status()
        content = r.json()["choices"][0]["message"]["content"]
    except (
        requests.RequestException,
        ValueError,
        KeyError,
        IndexError,
        TypeError,
    ) as e:
        raise LLMError(f"LLM request failed: {e}") from e

    # Defensive: drop any <think> block in case thinking was not disabled.
    content = re.sub(r"<think>.*?</think>", "", content or "", flags=re.DOTALL).strip()
    try:
        picked = json.loads(content)
    except ValueError as e:
        raise LLMError(f"LLM returned invalid JSON: {content[:200]!r}") from e
    if not isinstance(picked, dict):
        raise LLMError(f"LLM returned {type(picked).__name__}, expected an object")

    tags = {}
    for name, most, options in categories:
        values = picked.get(name) or []
        if not isinstance(values, list):
            values = [values]
        allowed = set(options)
        kept = [
            v
            for v in dict.fromkeys(v for v in values if isinstance(v, str))
            if v in allowed
        ]
        tags[name] = kept[:most]
    return tags
