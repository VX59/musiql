# Knowledge Graph: Tag Ontology

> Status: **built** ([build order](#build-order)): the tagger and tool enums read the vocabulary from `musiql-kg`, broad tags are expanded by the tools (prompt v15), and `search_by_tags` falls back to closest matches (prompt v16), and the agent can walk the graph with `explore_tags` (prompt v18, §5.5). §7 is future work.

This adds a small knowledge graph of official tag definitions and core concepts (record, album, artist, tag, user, library). The API, the tagging worker and the nl-search agent all read it. The LLM still decides which tags a request implies; that is its job and it is good at it. The graph helps on the server side, after the model has chosen: it expands broad tags into narrow ones and relaxes searches that find nothing. Since v18 the LLM can also read the graph through one tool, `explore_tags` (§5.5), to get from an activity or feel to the tags that carry it.

The graph itself, its file format and the SDK are documented in [musiql-kg/README.md](../musiql-kg/README.md). This doc covers why it exists and how the main repo uses it.

Builds on [nl-search-tags.md](nl-search-tags.md) (the tag tools) and [audio-tagging-service.md](audio-tagging-service.md) (the tagger).

---

## 1. The problem

The tag vocabulary in `tagging/labels.py` is a flat list of strings per category. The agent receives the labels as enums and has to work out on its own how they connect. A 4B model with an 8k context does this badly:

- **No hierarchy.** "Rap" has to be listed out as seven style labels, and it can't be: the tools accept at most 3 labels per category, so "all rap" was not expressible at all. The /history prompt hardcodes `style=[trap, street rap, melodic rap]` for "my favourite rap" because nothing else knows that. Every label the model writes costs about 55 ms ([nl-search-latency.md](nl-search-latency.md)).
- **Overlaps nobody records** (written down in this design, used only [later](#7-later)):
  - `style: lo-fi hip hop` ↔ `production: lo-fi`
  - `style: chiptune` ↔ `instruments: 8-bit chiptune sounds`
  - `mood: nostalgic` ↔ `themes: nostalgia`
  - `style: trap` ↔ `drums: heavy 808 bass`
- **Empty results end the turn.** When a required tag matches nothing, the tool says so and the model has to work out what to drop. It often doesn't: in the logs it repeated the identical failing call up to 11 times, then returned an empty list.
- **A label is its own identity.** The stored value, the text CLAP embeds and the word the LLM sees are one string. Renaming any of them is a rescore.

Turning everyday words into tags is **not** the problem. "Chill stuff to smoke to" becomes `mood=[chill], energy=[laid back]` without help. When the mapping went wrong ("ghetto music" came back as dark trap), the cause was the model copying the prompt example, which prompt v9 fixed ([nl-search-tags.md §4](nl-search-tags.md#4-search_by_tags)). So there is no phrase table or synonym list: it could never be complete, and it would duplicate what the model already does.

Giving the model definitions doesn't help either. 131 definitions would not fit beside the ~5k-token cached prefix. The gaps above are structural, so the fix is structural: give the model broad labels to write, and let the server handle hierarchy and fallbacks.

---

## 2. Goals and non-goals

**Goals**
- One source of truth for the tag vocabulary. Each tag gets a stable id, a label, a definition, parents and related tags. `labels.py`, the tool enums and the lyric tagger are all built from it.
- Broad tags (`hip hop`, `rock`, `electronic`) are valid tool arguments, and the server expands them.
- A search whose required tag matches nothing within an artist, library, year or history filter returns the closest matches instead, with a note, in the same call.
- Labels can be renamed or reworded without a rescore. A change that does need a rescore can't be merged by accident.

**Non-goals**
- **A triplestore, SPARQL, OWL or RDF libraries.** The vocabulary is a few hundred concepts. YAML and about 500 lines of Python cover it.
- **Copying instance data into the graph.** Tracks, albums, artists and their tags stay in Postgres. Keeping two copies in sync would buy nothing at ~900 tracks.
- **Mapping words to tags on the server.** No phrase tables, synonym lists or keyword hints. The LLM infers tags from the request and the enum labels.
- **Putting the graph in the prompt.** No definitions, no `related` lists and no URIs go into the system prompt or the tool schemas. The model sees labels in enums. It reads definitions and links only on demand, through `explore_tags` (§5.5), which reverses the original "never show the graph to the LLM" rule for that one tool.
- **Artist aliases.** "Ye" / "Kanye West" style aliases are instance data that changes with the catalog. When they're needed they go in a Postgres table, not in `musiql-kg`.
- **Tool descriptions from the graph.** Tool and argument descriptions are prompt engineering ("only if the request implies it", argument order). They stay in `nl_search/` where they're tuned and versioned with `PROMPT_VERSION`.

---

## 3. What goes where

| Piece | Lives in | Notes |
|---|---|---|
| Tag concepts, categories, definitions, relations | `musiql-kg/musiql_kg/graphs/` | YAML. [Format](../musiql-kg/README.md#vocabulary) |
| Schema: Record, Album, Artist, Tag, User, Library and their properties | `musiql-kg/…/schema.yaml` | Definitions plus the table or column each maps to |
| SDK: load, look up, expand | `musiql_kg` package | Pure Python, depends only on PyYAML |
| `labels_version` | `musiql-kg/…/meta.yaml` | `tagging.labels.LABELS_VERSION` now reads it from the SDK |
| CLAP model, logit scale, `TOP_K`, `RELATIVE_CUTOFF`, `select_labels` | `tagging/labels.py` | Scoring rules stay with the tagger |
| Which tags each track has, raw scores, embeddings | Postgres (`music_repository.tags`, `track_embeddings`) | Unchanged |
| Tool schemas, descriptions, prompt | `nl_search/` | Unchanged in kind. Enums come from the SDK |

Each tag has an id like `style/trap` and a URI like `tag:style/trap`, next to the existing `record:`, `album:` and `artist:` URIs. Tag ids are readable slugs, not random strings, because people choose them and read them in code.

---

## 4. Concepts that matter for search

Two relations are modelled. Adding another needs a query that uses it.

| Relation | Used by | Example |
|---|---|---|
| `broader` / `narrower` | Expansion ([§5.1](#51-broad-tags)) | `hip hop` → trap, drill, street rap, … |
| `related` | Nothing yet; recorded for [§7](#7-later). The related-tag fallback was tried and dropped ([§5.2](#52-closest-match-fallback)) | `drill` ↔ `trap`, `street rap` |

### Proposed style hierarchy

The current 28 style labels, grouped. A concept in **bold** is abstract (new, not scored by CLAP, never stored on a track). Concepts that already exist as labels can be parents too.

| Parent | Children |
|---|---|
| **hip hop** | trap, drill, street rap, boom bap hip hop, melodic rap, cloud rap, lo-fi hip hop |
| **rock** | indie rock, classic rock, hard rock, alternative rock, funk rock, punk rock, metal |
| **soul and R&B** | R&B, neo soul |
| pop | indie pop |
| **electronic** | house, dubstep, synthwave, chiptune |
| **soundtrack** | video game soundtrack, orchestral film score |
| funk | funk rock (second parent) |

jazz, folk and country have no parent and no children.

This adds 5 abstract values to the `style` enum (hip hop, rock, soul and R&B, electronic, soundtrack). In return, "rap" costs 1 label instead of 7.

### Vocals hierarchy

| Parent | Children |
|---|---|
| **rapping** | hip hop rapping, aggressive shouted rapping, fast rapping, melodic auto-tuned rapping |
| **singing** | rock singing, pop singing, soulful R&B singing, falsetto singing, a choir, melodic auto-tuned rapping (second parent) |

spoken word has no parent. This covers "songs with singing, no rap" in one argument. It adds 2 more enum values.

Both tag tools carry `style` and `vocals`, so the 7 values cost about 42 tokens on the cached prefix.

The full draft is in [musiql-kg/musiql_kg/graphs/](../musiql-kg/musiql_kg/graphs/): 138 concepts (131 scored, 7 abstract) and 111 `related` links.

---

## 5. Changes to search

### 5.1 Broad tags

`tag_args.py` builds each enum from `kg.labels(category, abstract=True)`, so `hip hop` is a valid value. Before `_tag_conditions` / `_tag_rank` build SQL, `search_by_tags` and `search_similar` run every category through `kg.expand(category, labels)`:

```
style=[hip hop]  →  style ∈ {trap, drill, street rap, boom bap hip hop, melodic rap, cloud rap, lo-fi hip hop}
```

- The `MAX_LABELS = 3` cap applies to what the model writes, not to the expanded set.
- **A category with a broad label filters but doesn't rank** (`_rank_filters`). Ranking by the best raw CLAP score among the expanded labels doesn't work, because raw scores aren't comparable across labels: in testing, `style=[hip hop]` put only lo-fi hip hop tracks first, because that label scores highest on most tracks. Mixing in a specific label (`electronic` + `jazz`) ranked every track by its jazz score, pushing electronic tracks to the back. So "dark hip hop" is only hip hop, darkest first, and bare `style=[hip hop]` is newest first, as lyric-only searches already are. Specific labels rank as before.
- `_matched_tags` keeps reporting the specific stored labels a track matched (`style: drill`), so the `reason` stays specific.
- The `_HISTORY_LINE` example becomes `style=[hip hop]`.

### 5.2 Closest-match fallback

The design was a **related-tag fallback**: when a required tag matched nothing, retry with its `related` labels (`drill` → `trap`, `street rap`). It was built and replayed against every empty `search_by_tags` call in `NLSearchLog` (17 distinct calls from 186 jobs). It rescued 3, all with off-target results, so it was dropped. The replay showed the real failure: a required tag **combined with an artist, library, year or history filter**, where none of those tracks have the tag. "Upbeat Tony Bennett" required `energy=[high energy]`, but he has no high-energy tracks, and the model repeated the same call 11 times. Nearby tags can't help, because the useful answer is his tracks, most upbeat first.

What was built instead (prompt v16): when `search_by_tags` matches nothing, at least one category is required, and an artist, library, year or history filter is set, the tool runs the search again with the tags **only ordering** the results:

1. Closest to the required tags first (their CLAP score; broad labels don't count, as in [§5.1](#51-broad-tags)).
2. Then by how many requested categories match.
3. Then by the overall tag score, or newest first.

The result starts with `note: no track has the required tags (energy) together with artist; these are the closest, best match first, and may not have those tags`, so the model can say so in `reason`. Searches without those filters are unchanged: across the whole catalog, an empty result means the tags really don't exist together, and the existing "try fewer categories" message stays.

Replaying the 17 calls: 7 match normally now (they were tracks not yet tagged), 9 get closest matches (Tony Bennett's one track; Big L's tracks, saddest first, including "Forever", the song the user asked for), and 1 is an old v8 call the current schema rejects.

Still not handled: the model adding filters nobody asked for. "80s rock and roll" set `in_my_library=false`, which leaves 39 tracks for that user, none of them 80s-sounding, and it didn't use `style=[rock]`. The fallback gives the most 80s-sounding of those 39 with an honest note, but the real fix is the model's call.

The `related` links stay in the graph, unused by search. They're recorded for [§7](#7-later) and for humans.

### 5.3 Reading stored tags

Stored tags stay as they are: `tags -> 'labels' -> category` is a list of `stored` values. Today `stored == label` for every concept, so **there is no data migration**. The only code that reads stored labels back for display is `_matched_tags`. It maps through `kg.by_stored(...)` so it shows the current label. A label can then be renamed without touching Postgres.

### 5.5 `explore_tags`

Added in prompt v18. A request like "music for cardio" names an activity, not a sound. The model can guess `energy=[high energy]`, but that tag is on most of the catalog. `explore_tags` lets it walk one step from that guess: for each tag it gets the definition, how many tracks have it, and its `broader`, `narrower` and `related` tags in **every** category (the search fallback only uses same-category links), each with a track count:

```
energy: high energy (574 tracks): Driving and energetic.
  related: energy=[moderate energy (94), extremely intense (170)]; mood=[uplifting (182), triumphant (129), confident (144)]; drums=[breakbeat drums (74)]; style=[house (42), dubstep (35), trap (134), punk rock (55)]
```

The model then calls `search_by_tags` with the tags that fit. Neighbours are written in `search_by_tags` argument form so they can be copied across. A count of 0 tells the model not to search on that tag. The argument is `tags`, up to 4 plain strings like `"energy: high energy"`. It is not one enum array per category, because those cost 1,001 schema tokens on every LLM call; that pushed the fixed prefix to about 6.1k of the 8k context, and a job overflowed. As strings the schema is 211 tokens. The labels the model can use are already in `search_by_tags`' enums. The tool matches labels case-insensitively, and an unknown tag comes back as a note with the closest labels. The tool runs one `count(*) FILTER (...)` query for every tag it shows, limited to played tracks in `/history` jobs.

The tool is only as good as the cross-category links. Graph version 2 added them on the `energy` concepts, including links to styles. Version 3 (prompt v19) removes the style links, because the model swapped them in for the genre the user named: "cardio hard rock" explored `high energy`, saw house, dubstep and trap, and searched for those instead of hard rock. What remains: `high energy` → uplifting, triumphant, confident, breakbeat drums; `extremely intense` → aggressive, angry, aggressive shouted rapping; `very calm` and `laid back` → no drums, atmospheric, minimal, lo-fi. Prompt v19 also says to explore only the tag the activity suggests, and to keep every tag the user named in the search and in `require`. In v19 `explore_tags` takes only the sound categories other than `era`. When era and the lyric categories were on offer, the model filled them with `era=2010s`, `themes=street life`, `lyric_style=storytelling` on nearly every call and in one of three test runs carried them into the search, which then found nothing. The rule's example is "jazz for a dinner party", an activity nobody is likely to ask for: with "cardio hard rock" as the example, a plain "music for cardio" came back as hard rock in one of three runs. Relations aren't in the scoring fingerprint, so adding links needs no rescore. Watch `NLSearchLog` for v18: count how often `explore_tags` is called and whether it is followed by a `search_by_tags`, and compare tool calls and seconds per job with v17.

### 5.4 Prompt

Bump `PROMPT_VERSION` to `v15`. The new abstract values change the tool schema. Rule 5 gains one sentence:

> Broad labels like hip hop, rock, electronic, rapping or singing cover all their sub-styles, so use them instead of listing sub-styles.

`NLSearchLog` gets a `kg_version` column next to `prompt_version`, set from `kg.version`, so a replay can tell whether a change in behaviour came from the prompt or from the graph.

---

## 6. Changes to tagging

| File | Change |
|---|---|
| `tagging/labels.py` | `SOUND_LABELS`, `LYRIC_LABELS`, `parse_sound_labels` and `parse_lyric_labels` are gone. `sound_vocabulary(kg=None)` returns `[(category, templates, stored values, clap texts)]` and `lyric_vocabulary(kg=None)` returns `[(category, max labels, stored values)]`, both from the SDK. `LABELS_VERSION` is `load().labels_version`. The scoring rules (`CLAP_MODEL`, `LOGIT_SCALE`, `TOP_K`, `select_labels`, …) are unchanged. |
| `tagging/clap.py` | `embed_labels(kg=None)` loops over `sound_vocabulary(kg)`. Prompts are `template.format(clap_text)`, and score keys are stored values. To try edited graphs, pass `embed_labels(load(path))`. |
| `tagging/lyrics.py` | `lyric_tags(..., kg=None)` builds its schema from `lyric_vocabulary(kg)`. The tagging prompt is unchanged. |
| `tagging/worker.py` | `LYRIC_KEYS` from `lyric_vocabulary()`. |
| `tagging/rescore.py` | Docstring only; it still imports `LABELS_VERSION`. |

---

## 7. Later

Build these only when `NLSearchLog` shows they're needed.

- **Lyric definitions in the tagger prompt.** List each lyric label with its `definition` (about 500 tokens across 34 labels) so the lyric LLM can tell `braggadocio` from `flexing wealth`. Lyric definitions then join the scoring fingerprint, `labels_version` goes to 2, and every lyric-tagged track is re-tagged by rebuilding and rerunning the tagger image. The worker would need to pick up rows whose `lyrics.labels_version` is older than the SDK's; today it only retries `llm_failed` rows. Lyric text isn't stored, so that is about 900 LRCLIB lookups and 900 LLM calls. Do it only if lyric searches look wrong in the logs.
- **"More / less X".** "Like X but more upbeat": mark `energy` and `era` as ordered scales in the graph and add a lookup for the next level up or down, then pass that to `search_similar`.
- **Cross-category expansion.** `style: lo-fi hip hop` as a soft preference for `production: lo-fi`, using cross-category `related` links as ranking boosts, never as filters.
- **Contradiction checks.** An `excludes` relation (`energy: very calm` vs `mood: aggressive`) that the tool layer uses to drop one of two required categories that can't both hold.
- **Album and artist search.** Roll tags up `onAlbum` / `performedBy` (an album's label distribution, an artist's mean embedding) for "dark albums" or "artists like X". The schema graph already names those properties.
- **External ids.** `exact_match: wikidata:Q…` on style concepts, to import genre hierarchies later.

---

## 8. Changes by file

**musiql-kg** (new package, [README](../musiql-kg/README.md))

| File | Change |
|---|---|
| `musiql_kg/graphs/tags/sound.yaml`, `lyrics.yaml` | The current vocabulary, one concept per label with `stored == label`, plus the style hierarchy (§4), `related` links and definitions |
| `musiql_kg/graphs/schema.yaml`, `meta.yaml` | Schema terms; `version: 1`, `labels_version: 1` (today's `LABELS_VERSION`) |
| `musiql_kg/*.py` | Loader, validation, `expand`, CLI |

**musiql**

| File | Change |
|---|---|
| `pyproject.toml`, `uv.lock` | `musiql-kg` is a uv workspace member and an editable dependency. Ruff's `extend-exclude` includes it, as for the other submodules |
| `Dockerfile`, `Dockerfile.tagger` | Copy `musiql-kg`'s `pyproject.toml`, `README.md` and `musiql_kg/` to `/tmp` and `pip install` it. `Dockerfile` no longer copies `tagging/`: `nl_search/tag_args.py` was the API's only importer. `requirements.txt` is unchanged (PyYAML was already in it) |
| `nl_search/tag_args.py` | Enums from `kg.labels(category, abstract=True)` |
| `nl_search/tools.py` | `_expand_tags` (via `kg.expand`) before building tag SQL in `search_by_tags` and `search_similar`; `_rank_filters` so broad labels don't rank; `_tag_display` (via `by_stored`) when formatting matched tags; `_closest_note` and `build(rank_only=True)` for the closest-match fallback in `search_by_tags` |
| `nl_search/prompt.py` | Rule 5 sentence, `_HISTORY_LINE` example, `PROMPT_VERSION = "v15"`; v18 adds the `explore_tags` sentence to rule 5 |
| `nl_search/tools.py` (v18) | `explore_tags` tool with `_explore_neighbours`, `_tag_has` and `_format_explored` |
| `nl_search/log.py` | Writes `kg_version` from `musiql_kg.load().version` |
| `database/models.py` + `migrations/versions/a84ac2e734bf_nl_search_log_kg_version.py` | `NLSearchLog.kg_version`, nullable integer. Apply the migration before deploying, or every log write fails (logging is best-effort, so jobs still succeed, but their logs are lost) |
| `tagging/labels.py`, `clap.py`, `lyrics.py`, `worker.py`, `rescore.py` | See §6 |
| CI | Nothing to change: `integration.yml` already checks out submodules recursively |
| `docs/nl-search-tags.md`, `docs/audio-tagging-service.md` | Point vocabulary references here |

### Build order

1. **Package with the current vocabulary only.** ✅ Done. The graphs carry the full draft (hierarchy, relations, definitions) but nothing reads relations yet, and `stored == label` everywhere. `tagging/` and `tag_args.py` read the SDK. Verified byte-for-byte identical before and after: the `build_tools(...)` JSON schemas in both scopes, the lyric tagger's request schema, and every CLAP label and prompt.
2. **Hierarchy and expansion** (§4, §5.1) plus the prompt change. ✅ Done. The only schema change is the 7 broad labels in the `style` / `vocals` enums of `search_by_tags` and `search_similar`. `hip hop` builds the same SQL as its 7 sub-labels. The tools were checked read-only against the catalog; the LLM checks in [§9](#9-verification) still need running.
3. **Closest-match fallback** (§5.2). ✅ Done, prompt v16. Replaces the related-tag fallback, which the log replay didn't support.

Steps 2 and 3 each bump `PROMPT_VERSION`, so each can be judged on its own in the logs.

---

## 9. Verification

There's no test suite in the main repo. `musiql-kg` has its own tests for the loader and SDK. Check search by hand against the real library, reading the traces:

| Query | Expect |
|---|---|
| "play some rap" | One `search_by_tags(style=[hip hop])`; results span several sub-styles |
| "my favourite rap from last month" (/history) | `style=[hip hop], played_since=30d, sort=most_played` |
| "something to sleep to" | The model picks calm tags itself (e.g. `energy=[very calm]`); no change from v14 |
| "upbeat tony bennett" | One `search_by_tags` call with `artist` and `energy`; `note:` line, his tracks most energetic first; `reason` says none are really upbeat |
| "chill lo-fi hip hop" | `style=[lo-fi hip hop]`, not expanded to all of hip hop |

Then replay the last 30 days of `NLSearchLog` under each new prompt version and compare with v14:
- tool calls per job and seconds per job should drop
- empty results should drop
- no query that worked under v14 should fail
