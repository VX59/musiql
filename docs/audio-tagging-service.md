# Audio Tagging Worker

> Status: **design draft**. The tagging logic exists as a ComfyUI prototype (`~/comfy/ComfyUI/custom_nodes/comfyui_musiql`). Nothing described here is built yet.

This worker writes searchable tags to every track's `music_repository.tags` column. It writes them **once per track**, soon after the scraper records the track. The tags describe how a track sounds (style, mood, instruments, …) and what its lyrics are about (themes, sentiment, …). Search agents filter on them.

Background on how we got here, including the models that were tried and rejected: [audio-qualia-track-loader.md](audio-qualia-track-loader.md).

---

## 1. Goals and non-goals

**Goals**
- Every track gets tagged exactly once, without anyone having to start it by hand.
- Tagging never slows down recording. The scraper records in real time, so any time spent tagging inside its loop would delay recording.
- It runs on CPU only and does not need the GPU node.
- Changing the label vocabulary later must not mean downloading and processing every track's audio again.
- Tags are stored in a form that nl-search tools can filter with plain SQL.
- "More like this": given a track, a backend function returns the tracks that sound closest to it, for the search agent to use ([§10](#10-nearest-neighbour-search-similar_tracks)).

**Non-goals (for now)**
- **nl-search integration.** The `search_by_tags` and `search_similar` tools, the prompt update and the tag index come in a separate PR: [nl-search-tags.md](nl-search-tags.md).
- Text-to-sound search ("eerie bells over hard drums", a `search_by_sound` tool). It needs the CLAP text encoder inside the nl-search worker, so it is deferred beyond the nl-search PR ([nl-search-tags.md §8](nl-search-tags.md#8-later)). The track-to-track backend function is in scope ([§10](#10-nearest-neighbour-search-similar_tracks)); the agent tool that calls it is in the nl-search PR.
- A synchronous HTTP tagging API. Nothing needs tags back within a request.
- Retagging when a model improves. That is a deliberate, manual backfill ([§7](#7-changing-labels-without-reprocessing-audio)).

---

## 2. Where it runs

```mermaid
flowchart LR
    subgraph scraper["scraper (existing, unchanged)"]
        R[record WAV] --> U[upload musiql_dump/&lt;uri&gt;.wav] --> I["INSERT music_repository<br/>tags = NULL"]
    end
    subgraph tagger["tagger worker (new process, CPU) — the only DB writer"]
        P["poll: tags IS NULL<br/>FOR UPDATE SKIP LOCKED"] --> A["CLAP (in-process):<br/>audio → embedding → sound tags"]
        P --> L["LRCLIB lookup → lyrics text"]
        L --> Q["ask LLM for lyric tags<br/>(themes, sentiment, style)"]
        A --> W["assemble JSON → UPDATE tags"]
        Q --> W
    end
    I -. "row with tags = NULL" .-> P
    S3[("Garage S3")] --> A
    Q <-- "lyrics text in,<br/>labels out" --> LLM["Qwen3-4B on llama.cpp<br/>(existing nl-search server)"]
```

**Who does what.** Two models produce tags, each for the part of the song it can perceive. Only the worker writes to the database.

| Component | Input | Produces | Writes to DB? |
|---|---|---|---|
| **CLAP** (`larger_clap_music_and_speech`, in-process, CPU) | The audio | **Sound tags:** style, era, vocals, mood, energy, instruments, drums, production. It also produces the track embedding. | No |
| **LRCLIB** (external lookup) | Title, artist, album, duration | The lyrics text, and whether the track is instrumental | No |
| **Qwen3-4B** (existing nl-search llama.cpp server, over HTTP) | The lyrics **text only**, never audio | **Lyric tags:** themes, sentiment and lyric style, chosen from fixed lists enforced by a JSON schema | No |
| **Tagger worker** | All of the above | Assembles the tags JSON | **Yes**, the only writer |

CLAP can't hear words, so themes, sentiment and lyric style can only come from the lyrics. That is the only job Qwen has here. If the LLM server is down, a track still gets its sound tags, and its lyric tags are filled in later ([§5](#5-tags-json)).

**Decision: a separate process. It consumes the scraper's output and is not part of the scraper loop.**

| Option | Verdict |
|---|---|
| Inside the scraper loop | ❌ The loop records in real time, so every second spent tagging is a second not spent recording. It would also put torch, transformers and the CLAP weights (about 2 GB) into an image that already carries librespot and PulseAudio. |
| **Separate worker process** | ✅ It reads `tags IS NULL` rows. It is independent of the scraper and can be restarted, scaled or redeployed on its own. Running it again is safe, because a tagged row is never selected again. |
| HTTP service | ❌ It would need a caller and a queue, and no caller needs a synchronous answer. |
| ComfyUI on the GPU node | ❌ CLAP doesn't need a GPU. ComfyUI remains the **tuning bench** where label sets are tried out ([§8](#8-comfyui-stays-the-tuning-bench)). |

**The queue is the `tags` column.** The tagger works on any row where `tags IS NULL`, whatever put it there: the scraper, a manual upload, or the existing library. No new table, no message broker, and no change to the scraper is needed.

**Fully decoupled from the scraper.** The tagger has no code, process or runtime dependency on the scraper. It shares only the DB and the S3 bucket. That matters because **the existing ~900 untagged tracks have to be tagged before any newly recorded music**:
- The backlog doesn't need the scraper to be running at all. The tagger can backfill the library with the scraper stopped.
- Rows are claimed **oldest `created` first**. A song recorded during the backfill is newer than every backlog row, so it waits until the backlog is done.
- Once the backlog is empty, the same loop simply picks up each new recording as it lands.

**Code location.** The worker lives in a new top-level package, `tagging/`, in this repo, alongside `nl_search/`. It has its own image, `Dockerfile.tagger`, built the same way as `Dockerfile.load_models`. The scraper's repo (`internal_tools`) doesn't change.

---

## 3. Throughput

These figures were measured on the prototype (CPU, `larger_clap_music_and_speech`):

| Step | Time per track |
|---|---|
| Download WAV from Garage and decode at 48 kHz | ~1 s |
| CLAP: about 10 chunks of 10 s each, plus label scoring | ~1–3 s |
| LRCLIB lookup | < 1 s |
| Qwen3-4B lyric tags | ~1–3 s |
| **Total** | **~3–7 s** |

- **New songs:** the scraper produces at most one track per track length (about 3 minutes), so a single worker is idle almost all the time.
- **Backfill:** 897 tracks × ~5 s is about **75 minutes**, done once.
- **Memory:** about 2 GB RAM, mostly the CLAP model and torch. It needs a CPU-only torch wheel and no CUDA.

So **one worker process** is enough. `SKIP LOCKED` makes a second worker safe if one is ever needed, but none is planned.

---

## 4. Pipeline per track

```
claim row  →  fetch WAV  →  CLAP embedding  →  sound scores
                    └→ track metadata  →  LRCLIB  →  lyric tags (LLM)
           →  assemble tags JSON  →  UPDATE … SET tags = …  →  commit
```

1. **Claim.** Select one row with `tags IS NULL`, oldest `created` first, using `FOR UPDATE SKIP LOCKED`. Hold it inside the transaction until the update is done.
2. **Audio.** Download `musiql_dump/<uri>.wav` directly with `boto3_tools.S3`. The worker runs inside the cluster, so it doesn't need `/presign` or the API.
3. **CLAP.**
   - Load mono 48 kHz audio and cut a 10 s chunk every 20 s.
   - Embed the chunks, average them and normalise, giving **one 512-number track embedding**.
   - Compare the embedding against every label set ([§6](#6-label-vocabulary)).
4. **Lyrics.**
   - Read title, artists, album and `duration_ms` straight from the DB. This is the same query as `GET /track/{uri}`.
   - Call LRCLIB `/api/get`. If it returns nothing, fall back to `/api/search`.
   - If LRCLIB reports `instrumental: true`, record that and skip the LLM.
5. **Lyric tags.**
   - Send the lyrics to the nl-search llama.cpp server (`LLM_API_URL`, `LLM_MODEL`) with a `json_schema` response format that only allows the label vocabulary.
6. **Write** the JSON ([§5](#5-tags-json)) and commit.

**Lessons from the prototype that the implementation must keep:**
- **`laion/larger_clap_music` is broken** with transformers 4.57: its audio embeddings barely depend on the input. Use `laion/larger_clap_music_and_speech`.
- **JSON schemas sent to llama.cpp must give `"type"` on every array item.** An untyped `items` crashed the server.
- **Every array needs `maxItems`.** Without it, Qwen3-4B repeats labels until it runs out of tokens. Deduplicate the result anyway.
- **When a track is instrumental, drop CLAP's `vocals` category.** CLAP always picks some vocal style, even when there are no vocals.

---

## 5. Tags JSON

The worker stores **raw scores and the embedding, not just the final labels**. Thresholds can then change, or labels be added, without reprocessing any audio ([§7](#7-changing-labels-without-reprocessing-audio)).

```json
{
  "version": 1,
  "status": "done",
  "tagged_at": "2026-12-07T10:00:00Z",
  "labels": {
    "style": ["cloud rap", "street rap"],
    "mood": ["dark"],
    "drums": ["rapid trap hi-hats"],
    "themes": ["violence", "drugs", "street life"],
    "sentiment": ["negative"]
  },
  "sound": {
    "model": "laion/larger_clap_music_and_speech",
    "labels_version": 1,
    "scores": { "style": { "cloud rap": 0.52, "street rap": 0.51, "trap": 0.49 } }
  },
  "lyrics": {
    "status": "found",
    "source": "lrclib:10014429",
    "model": "Qwen/Qwen3-4B-GGUF:Q4_K_M",
    "labels_version": 1
  }
}
```

- **`labels`** holds the final tags after the relative cutoff (keep labels with a share of at least 0.7 × the top share). This is the only part search reads. A GIN index on `tags -> 'labels'` lets nl-search filter with `tags -> 'labels' -> 'style' ? 'trap'`.
- **`sound.scores`** holds every label's raw cosine score. Thresholds can be recomputed from these without touching the audio.
- **`lyrics.status`** is one of `found`, `instrumental`, `not_found` or `llm_failed`.
- **The embedding** does not go in the JSON. It goes in its own table (below).

**Schema addition:** a new table, `track_embeddings`, in a new migration after your `9407394fd6e4_tags`:

```
track_embeddings
  uri        TEXT PRIMARY KEY  REFERENCES music_repository (uri) ON DELETE CASCADE
  embedding  vector(512)       -- the track's CLAP vector, normalised to length 1
```

- **One row per track:** `uri → embedding`. The worker writes it in the same transaction as `tags`.
- **Why a separate table:** `music_repository` is read on every search and playback, and doesn't need to carry ~2 KB of vector per row that it rarely uses.
- **What it's used for:** re-scoring new labels without the audio ([§7](#7-changing-labels-without-reprocessing-audio)), and nearest-neighbour search ([§10](#10-nearest-neighbour-search-similar_tracks)).
- **Which model made it:** the embedding only means something for the CLAP model that produced it. That model is recorded in each track's `tags -> 'sound' -> 'model'`. Switching CLAP models means re-embedding every track (a full backfill).
- **pgvector is needed in this PR.** Your Postgres (`postgres:16`) doesn't have the extension yet. Switch the image to `pgvector/pgvector:pg16`: it is the same Postgres 16 with the extension added, so the existing data directory works unchanged. The migration then runs `CREATE EXTENSION IF NOT EXISTS vector` before creating the table.
- **Normalised vectors.** The worker averages the 10 s chunk vectors and re-normalises the result to length 1 before writing it. With unit vectors, cosine, Euclidean and inner-product distance all give the same ranking; we use cosine (`<=>`) because it is what CLAP was trained with.
- **SQLAlchemy:** the `pgvector` Python package provides `Vector(512)` for the model in `database/models.py`.

Lyrics text is **not** stored, only the tags derived from it. The GIN index on `tags -> 'labels'` belongs to the nl-search PR.

**Failures.**
- If a step fails, the worker writes `{"status": "failed", "error": "...", "attempts": n}` to `tags`, and the row stops matching `tags IS NULL`.
- A separate, slower pass retries rows where `status = 'failed' AND attempts < 3`. A track that is broken for good can't block the queue.
- If only the LLM is down, the sound tags are still written, with `lyrics.status = "llm_failed"`. The same retry pass fills in the lyric tags later.

---

## 6. Label vocabulary

The label sets live in `tagging/labels.py` as plain data, using the line format the ComfyUI nodes already use. Each set has a `LABELS_VERSION`. Starting point, tuned on four tracks in the prototype:

**Sound (CLAP):** `style` (28 labels), `era` (7), `vocals` (10), `mood` (18), `energy` (5), `instruments` (15), `drums` (7), `production` (7).

**Lyrics (LLM):** `themes` (up to 3 of 22), `sentiment` (1 of 4), `lyric_style` (up to 2 of 8).

**Known weak spots** (still true at hand-off):
- CLAP can't tell **whether** a track has vocals. LRCLIB's `instrumental` flag covers that.
- **Mood** is the noisiest sound category.
- **Era** reflects how the track sounds, not when it was released. The real release date is already in `albums.release_date`.
- Qwen3-4B tends to **fill every theme slot**, including weak picks.

---

## 7. Changing labels without reprocessing audio

Tagging runs once per track, but the vocabulary will change. Because the embedding is stored, changing the **sound** labels is cheap:

1. Edit the label sets and bump `LABELS_VERSION`.
2. Run `python -m tagging.rescore`. It embeds the new label text once, then for every track compares its stored `track_embeddings.embedding` with the label embeddings, and rewrites `sound.scores` and `labels`.
3. There is no audio download and no CLAP audio pass. For 897 tracks this takes seconds.

Changing the **lyric** labels needs the lyrics again. Lyrics aren't stored, so that means another LRCLIB lookup and LLM pass per track, but still no audio. Only switching the **CLAP model** requires reprocessing audio, and that is a deliberate full backfill.

---

## 8. ComfyUI stays the tuning bench

The ComfyUI nodes (Track Loader → CLAP Tags → Tags Report, plus Lyrics → Lyric Tags) remain the place to **try** label wordings on individual tracks and inspect the scores. Once a set looks right, copy it into `tagging/labels.py` and bump the version. Nothing in production depends on ComfyUI.

The two copies of the scoring code will drift. Once the `tagging/` package exists, the ComfyUI nodes should import from it instead of keeping their own copy.

---

## 9. Configuration and deployment

| Var | Purpose |
|---|---|
| `DB_*`, `AWS_*`, `S3_BUCKET` | Same as the scraper and API |
| `LLM_API_URL`, `LLM_MODEL` | Same llama.cpp server as nl-search |
| `TAGGER_POLL_SECONDS` | Idle poll interval, default 30 |
| `HF_HOME` | Model cache. Mount a volume so the ~750 MB CLAP download happens once |

LRCLIB needs no key. The worker sends only title, first artist, album and duration, with the User-Agent `musiql-tagger`.

**Deployment.** The tagger is built as a Docker image (`Dockerfile.tagger`) and runs in the k3s cluster:
- **A `Deployment` with `replicas: 1`.** One worker is enough ([§3](#3-throughput)), and restarts are safe because an untagged row is simply claimed again.
- **Env** comes from the same secret as the API and scraper.
- **A small PVC** mounted at `HF_HOME`, so the CLAP model is downloaded once and not on every pod restart.
- **Any CPU node will do.** There's no GPU request, so it doesn't need the GPU node.
- It needs network access to Postgres, Garage, the llama.cpp service and lrclib.net.

---

## 10. Nearest-neighbour search: `similar_tracks()`

Given a track, find the tracks whose CLAP embeddings are closest to it: "more like this". This is **not** a public API route. Users don't call it directly; the nl-search agent does, through a tool. This PR builds the backend function. The nl-search PR wraps it as a tool.

**Where:** `database/similarity.py`. It holds plain SQL and has no torch or CLAP imports, so the API process can import it without pulling in the tagger's dependencies.

```python
async def similar_tracks(session, uri: str, limit: int = 10) -> list[tuple[str, float]]:
    """Nearest tracks to `uri` by cosine distance, nearest first, excluding `uri` itself.
    Returns [] if `uri` has no embedding yet (not tagged)."""
```

**Query.** The source vector never leaves the database, so the caller needs no CLAP model and no vector handling in Python:

```sql
SELECT e.uri, e.embedding <=> src.embedding AS distance
FROM track_embeddings e
CROSS JOIN (SELECT embedding FROM track_embeddings WHERE uri = :uri) src
WHERE e.uri <> :uri
ORDER BY distance
LIMIT :limit;
```

It returns only `(uri, distance)` pairs. The tool layer adds titles, artists and albums with the existing `_hydrate()` in `nl_search/tools.py`, the same way the other search tools do.

**The tool (nl-search PR, [nl-search-tags.md §5](nl-search-tags.md#5-search_similar)):** a `search_similar` tool in `nl_search/tools.py`. The agent first resolves "Tek It by Cafuné" to a URI with the existing track search, then calls `search_similar(seed_uris=[uri])`. It takes up to five seeds and searches from their average embedding, so `similar_tracks()` grows a multi-seed signature there. It can combine the result with tag filters, e.g. "like Tek It but upbeat" means nearest neighbours filtered on `energy`. If the track isn't tagged yet, the tool says so instead of returning nothing.

**Notes:**
- **Cosine distance** (`<=>`): 0 means identical direction, 1 unrelated, 2 opposite. Treat it as a ranking, not a fixed similarity threshold.
- **No index needed yet.** At ~900 rows the exact scan takes a few milliseconds. When the library grows into the tens of thousands, add `CREATE INDEX ON track_embeddings USING hnsw (embedding vector_cosine_ops)`. The opclass must match the operator: a `vector_l2_ops` index would be silently ignored by a `<=>` query.
- **One CLAP model at a time.** Distances only mean something between embeddings from the same model. Since a model switch is a full backfill (§7), all rows always share one model.

---

## 11. Build order

1. Postgres image: switch to `pgvector/pgvector:pg16` in k3s.
2. Migration: `CREATE EXTENSION vector`, then create `track_embeddings` (`uri → vector(512)`).
3. `tagging/` package, moving the logic from the ComfyUI prototype: `clap.py`, `lyrics.py`, `labels.py`, `worker.py` (claim loop), `rescore.py`.
4. `Dockerfile.tagger` (CPU torch), deployed to k3s ([§9](#9-configuration-and-deployment)).
5. `database/similarity.py:similar_tracks()` ([§10](#10-nearest-neighbour-search-similar_tracks)). It can merge before the backfill finishes; untagged tracks just return no neighbours.
6. Backfill: start the worker and let it work through the 897 untagged tracks, oldest first (about 75 min). The scraper can be stopped or running; anything it records meanwhile queues behind the backlog.

**Separate PR:** the nl-search integration, designed in [nl-search-tags.md](nl-search-tags.md). That covers the GIN index on `tags -> 'labels'`, a `search_by_tags` tool, a multi-seed `search_similar` tool wrapping `similar_tracks()`, and updating the system prompt, which currently says the data has no mood, genre or lyrics information. Text-to-sound search (a `search_by_sound` tool, CLAP text encoder plus the same `<=>` query as [§10](#10-nearest-neighbour-search-similar_tracks)) is deferred ([nl-search-tags.md §8](nl-search-tags.md#8-later)).

---

## 12. Decisions

1. **Deployment:** a Docker image, deployed to the k3s cluster ([§9](#9-configuration-and-deployment)).
2. **Lyrics text is not stored.** Only the derived tags are kept. Retagging lyrics means looking them up on LRCLIB again.
3. **Raw scores are stored** in `sound.scores`, next to the final `labels`. Thresholds and ranking can change later without reprocessing.
4. **nl-search integration is a separate PR.** pgvector and the `similar_tracks()` backend function are in this one. Nearest-neighbour search is not exposed as a public API route; only the search agent uses it.
5. **Embeddings live in their own table**, `track_embeddings` (`uri → embedding`), not on `music_repository`.
6. **Cosine distance** (`<=>`) for nearest neighbours, over embeddings normalised to length 1.
