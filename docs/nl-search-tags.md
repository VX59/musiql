# NL Search: Tag and Similarity Tools

> Status: **design draft**. Builds on [nl-search.md](nl-search.md) (the agent) and [audio-tagging-service.md](audio-tagging-service.md) (the tagger that writes `music_repository.tags` and `track_embeddings`). The whole library is now tagged and embedded.

This is the nl-search integration PR that [audio-tagging-service.md §11](audio-tagging-service.md#11-build-order) deferred. It adds two tools to the search agent, rewrites the prompt rule that says the data has no mood or genre, and adds the tag index.

---

## 1. Goals and non-goals

**Goals**
- Requests about how music sounds or what it's about get answered: "dark trap with heavy 808s", "chill stuff from my library", "songs about heartbreak".
- "More like this" by sound: "songs that sound like Tek It", "more like the last few songs I played".
- Both combine with the filters people already use: "chill songs **in my library** from **the 2010s**", "like Tek It **but more upbeat**". That should take one tool call, not two lists the model has to merge.
- The model can't make up tags. Only labels from `tagging/labels.py` are accepted.

**Non-goals**
- **Text-to-sound search** ("eerie bells over hard drums" ranked against embeddings). It needs the CLAP text encoder (torch plus about 750 MB of weights) in the worker. Revisit it if `NLSearchLog` shows requests the tags can't express ([§8](#8-later)).
- **Folding tag filters into `search_tracks`.** `search_tracks` already has 10 arguments. Adding 11 enum arguments is too much for Qwen3-4B. Tags get their own tool.
- **Vector index.** At about 900 rows an exact scan takes a few milliseconds ([§6](#6-indexes)).

---

## 2. Tool overview

| Tool | Answers | Ranks by |
|---|---|---|
| `search_by_tags` (new) | "what sounds / is about X" | Sum of stored CLAP scores of the requested sound labels |
| `search_similar` (new) | "what **sounds like** this track" | Cosine distance between CLAP embeddings |
| `sample_from_my_model` (existing) | "what **I usually play after** this track" | GraphAMP random walk |

`search_similar` and `sample_from_my_model` both answer "more like this", in different senses. The prompt and both tool docstrings must spell out the difference ([§7](#7-prompt-changes-v4)). Otherwise the 4B model will pick between them at random.

---

## 3. Tag arguments are generated enums

Each tag category becomes one tool argument typed as `list[Literal[...]]`. The literal values come from `tagging/labels.py` when the module is imported:

```python
# nl_search/tag_args.py  (no torch: labels.py is plain Python)
from typing import Annotated, Literal
from tagging.labels import (
    SOUND_LABELS,
    LYRIC_LABELS,
    parse_sound_labels,
    parse_lyric_labels,
)

SOUND_CATEGORIES = {
    name: labels for name, _, labels in parse_sound_labels(SOUND_LABELS)
}
LYRIC_CATEGORIES = {
    name: labels for name, _, labels in parse_lyric_labels(LYRIC_LABELS)
}


def _arg(labels: list[str], desc: str):
    return Annotated[list[Literal[tuple(labels)]] | None, desc]


Mood = _arg(SOUND_CATEGORIES["mood"], "Moods; any of them may match")
Era = _arg(
    SOUND_CATEGORIES["era"],
    "Decade the track SOUNDS like, not its release date (use released_after/before for that)",
)
# … one per category
```

Why enums rather than one free-text `tags: list[str]`:
- llama.cpp turns the tool schema into a grammar, so the model **cannot** send a label that doesn't exist. Mapping words is left to the model: "sad vibes" becomes `mood: ["sad", "melancholic"]`.
- The model learns the vocabulary from the schema, so we don't need a `list_tags` tool or an extra round trip.
- When `labels.py` changes (and `LABELS_VERSION` is bumped), the schema follows automatically.

**Cost:** 131 labels add roughly 650 tokens to the tool schema. It's the same prefix on every request, so llama.cpp's prompt cache absorbs most of it. `search_similar` takes only a subset of categories ([§5](#5-search_similar)) so the labels aren't paid for twice in full.

**Semantics** (shared by both tools):
- Labels **within** a category are OR'd: `mood: [dark, eerie]` means dark *or* eerie.
- **Across** categories, `search_similar` ANDs them: `mood: [dark], energy: [high energy]` means both. `search_by_tags` uses `require` instead ([§4](#4-search_by_tags), prompt v8).
- Only rows with `tags->>'status' = 'done'` match. Untagged and failed rows never appear.
- Filtering on a lyric category (`themes`, `sentiment`, `lyric_style`) only matches tracks that have lyric tags. Instrumentals, tracks with no lyrics found and `llm_failed` rows drop out. That is correct: they have no themes.
- Filtering on `vocals` excludes instrumentals, because the tagger drops `vocals` for them.

The filter is written as JSONB containment, so the GIN index can serve it ([§6](#6-indexes)):

```python
def _tag_labels():
    # tags -> 'labels', spelled out so it matches the index expression (§6)
    return MusiqlRepository.tags.op("->", return_type=JSONB)(literal_column("'labels'"))


def _apply_tag_filters(stmt, filters: dict) -> Select:
    labels = _tag_labels()
    stmt = stmt.where(MusiqlRepository.tags["status"].astext == "done")
    for category in ALL_CATEGORIES:
        wanted = filters.get(category)
        if wanted:
            stmt = stmt.where(or_(*(labels.contains({category: [l]}) for l in wanted)))
    return stmt
```

(`tags -> 'labels' -> 'mood' ?| array[...]` would also work, but the GIN index can't serve `?|` on a nested path.)

---

## 4. `search_by_tags`

Searches the whole catalog by tags, optionally narrowed by artist, year and library.

| Arg | Type | Description |
|---|---|---|
| `style`, `era`, `vocals`, `mood`, `energy`, `instruments`, `drums`, `production` | list of enum | Sound tags (CLAP) |
| `themes`, `sentiment`, `lyric_style` | list of enum | Lyric tags (LLM over the lyrics) |
| `artist` | str | Substring of any credited artist |
| `released_after` / `released_before` | int (year) | Real release year from `Albums.release_date` |
| `in_my_library` | bool | `true` = only my library, `false` = exclude it |
| `require` | list of category names | Categories that must match. All other requested categories only rank the results |
| `limit` | int | ≤ row limit |

At least one tag argument is **required**. Called with none, the tool raises `ValueError("give at least one tag; use search_tracks for other filters")`, and the middleware returns that to the model as an error.

**Required and preferred categories (prompt v8).** All categories used to be AND'd. A 4B model piles on tags ("lo-fi hip hop, 2010s, chill, laid back, lo-fi, partying, storytelling"), and with AND that matched 0 or 1 tracks. A full and/or tree of tags was tried and rejected for two reasons. LangChain inlines the label enum at every level of the tree, so the schema came to about 6,000 tokens, which doesn't fit in the 8k context. And the model put every leaf under `all` anyway. The model now marks only the must-haves:
- **Categories in `require`** must all match (AND).
- **Other requested categories are preferences.** With no required category, a track must match at least one of them. With required categories, preferences only rank.
- **Ranking order:** number of preferences matched, then the CLAP score sum (below), then `uri`.
- **A required category with no labels** is ignored. If `require` is the only tag argument, the error names the missing labels and gives an example (`style=['trap', 'drill', 'street rap'] together with require=['style']`). Before that, the model repeated the bare `require` call 4 times.
- **An empty result** says which must-match categories and filters ruled everything out, and suggests requiring fewer.

| Request | Call |
|---|---|
| "chill stuff to smoke to" | `mood=[chill], energy=[laid back], production=[lo-fi]`: best matches first |
| "dark trap" | `style=[trap], mood=[dark], require=[style]`: only trap, darkest first |
| "sad songs about heartbreak" | `themes=[heartbreak], mood=[sad], require=[themes]`: only heartbreak songs, sad ones first |

**Keeping the model's calls small (prompt v9).** The model tended to fill every tag category, including ones the request never implied (piano, lo-fi and positive sentiment for "play ghetto music"), and then require all of them. Writing that took about 160 tokens (~9 s), the call found nothing, and the model had to retry. The fixes:
- **Grammar-enforced caps:** at most 3 labels per category and at most 2 entries in `require` (`maxItems`).
- **Prompt and description:** "only the categories the user's words imply, usually 1 to 3". The prompt example uses an unrelated genre ("sad piano songs"), because a 4B model copies its example. With "dark trap" as the example, "ghetto music" came back as dark trap.
- **`require` is the first argument.** llama.cpp's grammar makes the model write tool arguments in schema order. With `require` last, a model that started with `require` could add nothing after it. It then repeated `search_by_tags(require=[style])` 11 times until the step limit. With `require` first, it writes the requirement and then the labels.

Result: "play ghetto music" went from 30.8 s (2 tool calls, 283 tokens of arguments) to 10.7 s (1 call).

**CLAP score tie-break.** We stored every label's raw cosine score in `sound.scores`, so results come back "most X first", not newest first:

```
rank = Σ over requested sound categories of  max(score of each requested label in that category)
```

```python
def _tag_rank(filters):
    terms = []
    for category in SOUND_CATEGORIES:
        for_cat = [
            cast(MusiqlRepository.tags[("sound", "scores", category, l)].astext, Float)
            for l in filters.get(category) or []
        ]
        if for_cat:
            terms.append(func.coalesce(func.greatest(*for_cat), 0))
    return sum(terms) if terms else None
```

- Order by `rank DESC, uri`. When only lyric tags are requested (they have no scores), order by `created DESC, uri`, as `search_tracks` does.
- Raw cosine scores from different categories aren't on the same scale. That's acceptable here: the filter has already guaranteed every result carries the labels, so the rank only orders tracks that all match.

**Returns:** the usual track rows, plus a `tags` column listing the matched labels from the requested categories, so the model can explain its choice in `reason`:

```
uri|title|artists|album|year|duration_s|tags
Xk3…|<title>|<artists>|<album>|<year>|192|mood: dark; energy: high energy
(+4 more)
```

Docstring (what the LLM sees):

> Find tracks by how they sound (style, mood, energy, instruments, …) or what their lyrics are about (themes, sentiment, lyric_style). Labels in one category are alternatives; different categories must all match. Most strongly matching first. Can be narrowed by artist, release year or my library.

---

## 5. `search_similar`

Finds the tracks whose CLAP embeddings are closest to one or more seed tracks.

| Arg | Type | Description |
|---|---|---|
| `seed_uris` | list[str] **required**, 1–5 | Track URIs from earlier tool results |
| `style`, `era`, `vocals`, `mood`, `energy` | list of enum | Optional tag filters, for "like X but more Y" |
| `released_after` / `released_before` | int (year) | |
| `in_my_library` | bool | |
| `limit` | int | ≤ row limit |

**Which tag filters.** Only the five sound categories people use as modifiers ("but darker", "but more energetic", "but more 80s") are included. Instrument, drum, production and lyric filters are left out of this tool to keep its schema small. If the logs show people asking for them, add them back.

**Several seeds.** The query vector is the **average** of the seeds' embeddings (`AVG(embedding)`, a pgvector aggregate). Cosine ignores length, so it doesn't need re-normalising. This covers "more like the last few songs I played": `get_last_played` → `search_similar(seed_uris=[…])`. Seeds are excluded from the results.

**Query.** `database/similarity.py` grows from one fixed SQL string to a SQLAlchemy builder that takes extra conditions. The tool layer adds the library, year and tag filters to it:

```python
async def similar_tracks(
    session, uris: list[str], limit: int = 10, where: Sequence[ColumnElement] = ()
) -> list[tuple[str, float]]:
    src = (
        select(func.avg(TrackEmbeddings.embedding).label("v"))
        .where(TrackEmbeddings.uri.in_(uris))
        .scalar_subquery()
    )
    distance = TrackEmbeddings.embedding.cosine_distance(src).label("distance")
    stmt = (
        select(TrackEmbeddings.uri, distance)
        .join(MusiqlRepository, MusiqlRepository.uri == TrackEmbeddings.uri)
        .outerjoin(Albums, MusiqlRepository.album_uri == Albums.uri)
        .where(TrackEmbeddings.uri.not_in(uris), *where)
        .order_by(distance, TrackEmbeddings.uri)
        .limit(limit)
    )
```

The API image already ships the `pgvector` Python package (`database/models.py` imports it), so the module docstring's "no pgvector package" claim gets dropped. It still imports no torch or CLAP.

**Missing embeddings.**
- No seed has an embedding: `error: seed track is not tagged yet`.
- Some seeds have one: search from those, and prefix the result with `note: N seed(s) not tagged yet, ignored`. This follows `sample_from_my_model`'s `note:` convention.

**Returns:** track rows plus a `distance` column (cosine distance, 3 decimals). This lets the model notice when even the nearest match is far away.

Docstring:

> Find tracks that SOUND like the seed track(s), by audio similarity. Use for "sounds like X" / "similar to X". Optional filters narrow the results ("like X but more energetic"). For "what I usually play after X" use sample_from_my_model instead.

`sample_from_my_model`'s docstring changes to match: *"Get tracks I usually play after a seed track, from my listening habits. For tracks that sound alike use search_similar."*

---

## 6. Indexes

New migration:

```sql
CREATE INDEX ix_music_repository_tag_labels
  ON music_repository USING gin ((tags -> 'labels') jsonb_path_ops);
```

- `jsonb_path_ops` supports `@>` and is smaller than the default `jsonb_ops`. Tag filters only use `@>` ([§3](#3-tag-arguments-are-generated-enums)).
- The expression must be exactly `tags -> 'labels'` or the planner won't use it. `MusiqlRepository.tags["labels"]` does not produce that: SQLAlchemy 2.0 compiles it to the PG14 subscript form `tags['labels']`, which the planner treats as a different expression. The tools use a `_tag_labels()` helper that emits `tags -> 'labels'` explicitly with `.op("->")` and a literal key (not a bind parameter, so generic plans match too).
- At about 900 rows Postgres will usually seq-scan anyway. The index is there for when the library grows.

**No HNSW index yet.** When `track_embeddings` reaches the tens of thousands, add `USING hnsw (embedding vector_cosine_ops)`. At that point, `search_similar`'s filters combine with HNSW through pgvector's iterative scan (`SET hnsw.iterative_scan = relaxed_order`, pgvector ≥ 0.8). Without it, a filtered HNSW query can return fewer than `limit` rows.

---

## 7. Prompt changes (v4)

Bump `PROMPT_VERSION` to `"v4"`. Rule 5 is replaced, and two rules are added:

> 5. Tracks are tagged by sound (style, era, vocals, mood, energy, instruments, drums, production) and by lyrics (themes, sentiment, lyric_style). For requests about genre, mood, feel or lyric topics use search_by_tags. "era" is what a track sounds like; for when it was released use released_after/released_before. If a request can't be answered from tags, titles, artists, albums, years, the library or listening history, return an empty list and explain why in reason instead of guessing.
>
> 10. "Sounds like X" / "similar to X": find X's uri, then call search_similar. "What I usually play after X": sample_from_my_model.
>
> 11. Prefer one call with several filters over several calls you combine yourself, e.g. search_by_tags with in_my_library=true rather than search_by_tags plus get_my_library.

Rule numbers 6–9 stay the same, so the existing trace and log analysis still lines up.

### v5: URIs constrained by the grammar

The first end-to-end run showed the model inventing seed URIs instead of looking tracks up. In one run it generated `spotify:track:0q69n5k2…` and repeated it until `max_tokens` cut the tool call off mid-JSON, so llama.cpp returned a 500 error after about 28 s of wasted generation. Three fixes:

- **URI patterns in the tool schemas.** Every URI argument (`seed_uris`, `seed_uri`, `album_uri`, `after_track_uri`, `artist_uri`) and `NLSearchResult.uris` has a JSON-schema `pattern`: `^record:[A-Za-z0-9_-]{22}$`, or the `album:` / `artist:` form. llama.cpp compiles the pattern into the tool-call grammar. A test against the server confirmed that the model can then only write `record:` plus exactly 22 characters, so invented prefixes and runaway strings can't happen. The patterns live in `nl_search/formatting.py`.
- **Unknown seeds are errors.** `search_similar` and `sample_from_my_model` return `error: unknown track uri. Find the track with search_tracks first…` when the seed isn't in the catalog. Before this, `sample_from_my_model` silently random-walked from an unknown seed. When only some seeds are unknown, `search_similar` adds a `note:` line and ignores them.
- **Rule 10 (prompt v5)** now says to find X with `search_tracks` first and never write a uri yourself.

### v6: seed by title, not by uri

The v5 fixes worked as designed, but "similar to lately" still failed. The model invented a well-formed seed uri and got the unknown-uri error. It then called `search_tracks(title="lately", artist="lately")`. All filters must match, so that found nothing, and the model gave up. The weak step was the round trip of finding a uri and then reusing it, so the tools now do that step themselves:

- **`seed_title` / `seed_artist`** on `search_similar` and `sample_from_my_model`. The tool resolves the track itself, so "similar to X" is one call. Seed uris are still accepted (`seed_uris` / `seed_uri`), e.g. for `get_last_played` results.
  - Exact title matches rank first, then the shortest title.
  - A title like "Lately by Mike Sherm" is split into title and artist. If title plus artist finds nothing, the title alone is tried.
  - The result starts with `note: seed is 'Lately' by Mike Sherm (record:…)` and lists up to 3 other candidates.
- **`search_tracks`**: when several text filters match nothing, it returns `no tracks found; all filters must match together. Try again with only title or only artist.`
- **Unrequested filters**: the `in_my_library` description says to set it only when the user asks about their own library. `search_similar`'s description says to add filters only when the user asks for them.
- **Rule 10 (prompt v6)**: call `search_similar` / `sample_from_my_model` with `seed_title=X`.

---

## 8. Later

- **Text-to-sound search (`search_by_sound`).** Embed the query with the CLAP text encoder and rank with the same `<=>` query. It needs torch in the nl-search worker. Decide from `NLSearchLog`: look for queries that return empty with a `reason` mentioning sound that the tags can't express.
- **More `search_similar` filters** (instruments, drums, lyric themes), if the logs ask for them.
- **Mood quality.** `mood` is the noisiest CLAP category ([audio-tagging-service.md §6](audio-tagging-service.md#6-label-vocabulary)). If tag searches on mood look wrong, tune the labels on the ComfyUI bench and run `python -m tagging.rescore`. No tool change is needed.

---

## 9. Changes by file

| File | Change |
|---|---|
| `nl_search/tag_args.py` (new) | Enum argument types and category lists generated from `tagging/labels.py` |
| `nl_search/tools.py` | `_apply_tag_filters`, `_tag_rank`, `search_by_tags`, `search_similar`; new docstring for `sample_from_my_model`; both tools added to `build_tools` |
| `database/similarity.py` | `similar_tracks(session, uris, limit, where)` as a SQLAlchemy builder with multiple seeds and extra conditions |
| `nl_search/prompt.py` | Rules 5, 10 and 11; `PROMPT_VERSION = "v4"` |
| `migrations/versions/…_tag_labels_gin.py` (new) | GIN index ([§6](#6-indexes)) |
| `docs/nl-search.md` | Drop the "no genre/mood" non-goal; add both tools to §6; update §8 and §11 |
| `docs/audio-tagging-service.md` | Point its "separate PR" notes here; record that `search_by_sound` is deferred |

The nl-search worker image must be able to import `tagging.labels`. It is pure Python with no torch, so this only needs the `tagging/` package copied into the image, not its `requirements.txt`.

---

## 10. Verification

There's no test suite, so check by hand against the real library, reading each job's trace:

| Query | Expect |
|---|---|
| "dark trap" | One `search_by_tags(style=[trap], mood=[dark])` call; darkest first |
| "chill songs in my library from the 2010s" | One `search_by_tags` with `energy`/`mood`, `in_my_library=true`, `released_after=2010, released_before=2019` |
| "songs about heartbreak" | `search_by_tags(themes=[heartbreak])`; no instrumentals |
| "music that sounds like the 80s" | `era=[1980s]`, **not** `released_*` |
| "songs that sound like Tek It" | `search_tracks(title=…)` → `search_similar` |
| "like Tek It but more energetic" | `search_similar` with `energy=[high energy]` |
| "more like the last 3 songs I played" | `get_last_played(3)` → `search_similar(seed_uris=[3 uris])` |
| "what do I usually play after Tek It" | `sample_from_my_model`, **not** `search_similar` |
| "songs with a kazoo" | Empty list, `reason` says there is no such tag |

Also replay the last 30 days of `NLSearchLog` queries under v4 and compare them with v3. No query that worked before should start failing.
