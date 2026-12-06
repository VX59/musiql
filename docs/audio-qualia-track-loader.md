# Audio Qualia Pipeline: Track Loading and Section Windows

> Status: **design draft**. Nothing here is implemented yet.

The audio qualia pipeline adds Musiql metadata about **what a song is like**: the things you would remember about it if you forgot its title. It runs each track through Qwen2-Audio in ComfyUI. This doc covers how a track gets from Garage into the model, one song section at a time, **without writing the audio to disk**.

```mermaid
flowchart LR
    U["record URI"] --> L["MusiqlTrackLoader"]
    L -- "GET /presign/{uri} (JWT)" --> API["Musiql API"]
    API -- "presigned URL<br/>(no history write)" --> L
    L -- "PATH: url" --> SEG["MusiqlSectionWindows"]
    SEG -- "list[PATH]: url#t=s,e" --> Q["Qwen2_AQA<br/>(patched)"]
    SEG -- "list[STRING]: section prompt" --> Q
    Q -- "HTTP GET, in memory,<br/>cached per URL" --> S3[("Garage S3<br/>musiql_dump/&lt;id&gt;.wav")]
    Q --> T["list[STRING]: per-section qualia"]
```

---

## 1. Goals and non-goals

**Goals**
- Describe each track by the cues people actually use to recall a song ([§2](#2-what-we-extract)).
- Give the model windows that line up with the song's sections, because each kind of cue sits in a particular section.
- No audio is written to local disk. Each track is downloaded once per run, into memory.
- Machine reads never write a `MusiqlHistory` row. History drives GraphAMP training.
- ComfyUI never holds storage credentials. The Musiql API is the only thing that signs URLs.

**Non-goals (for now)**
- Writing the qualia back to the database. A later node or job will merge the per-section text into track metadata.
- Batch iteration over the catalogue.
- High-accuracy lyric transcription. See [§8](#8-open-questions).

---

## 2. What we extract

These are the things a listener uses to find a song without its title ("the one with the whistling intro that goes *oh-oh-oh*").

| Cue | Example | Where it usually lives |
|---|---|---|
| Hook | repeated lyric line, chorus melody, chant | chorus |
| Lyric fragments | any intelligible lines, language | verse, chorus |
| Vocal character | low/high register, raspy, breathy, falsetto, rap, duet, choir, autotune | verse, chorus |
| Signature sound | intro riff, synth lead, whistle, sample, drop | intro, chorus |
| Instrumentation and production | acoustic/electric, 808s, lo-fi, live band, orchestral | anywhere |
| Tempo and groove | fast/slow, danceable, swung, half-time | anywhere |
| Energy arc | quiet verse into big chorus, build, breakdown, key change | verse→chorus, bridge |
| Genre and era feel | "80s synth-pop", "2000s pop-punk" | anywhere |
| Opening and ending | cold open, slow build-in, fade-out, abrupt stop | intro, outro |

Because the cues cluster by section, the 30-second budget is spent per **section**, not at fixed positions.

---

## 3. Musiql API: `GET /presign/{uri}`

This goes in [musiql_api/musiql_api.py](../musiql_api/musiql_api.py), next to `/serve`. `/serve` can't be reused because it calls `track_history()` and writes a `MusiqlHistory` row with `duration_played=1.0`. Running the pipeline through it would look like the caller played every track in full.

- **Input**: `record:<id>` (the form stored in `MusiqlRepository.uri` and in the S3 key) or the bare 22-char id. A missing `record:` prefix is added.
- **Response**: `{"url": str, "expires_in": 3600}`, with no `X-history-id`.
- **Auth**: `Depends(get_current_user)`, the same as `/serve`.
- **Refactor**: pull the shared step (look up the record, 404 if missing, build `musiql_dump/<id>.wav`, sign it) into one helper. `/serve` becomes that helper plus `track_history`.

---

## 4. ComfyUI package: `custom_nodes/comfyui_musiql/`

This is a custom node package, not core. ComfyUI's AGENTS.md discourages product-specific code and new dependencies in core. Its only dependencies are `requests` and `librosa`, and both are already in ComfyUI's interpreter.

**Configuration** comes from environment variables, which are read when a node executes:

| Var | Purpose |
|---|---|
| `MUSIQL_API_URL` | Main API base URL, e.g. `http://localhost:8000` |
| `MUSIQL_USERNAME` / `MUSIQL_PASSWORD` | A normal Musiql user (for now, the owner's account). There is no service account. |

**Auth**: `POST /login/user` with `{username, password}` returns `{"token"}`. The JWT is cached at module level. On a `401` the node logs in again once and retries (tokens expire after 4 hours).

### 4.1 `MusiqlTrackLoader`

| | |
|---|---|
| Inputs | `uri: STRING` |
| Outputs | `PATH`, the presigned URL |
| `IS_CHANGED` | `f"{uri}:{int(time.time() // 3000)}"`, so a cached URL is always under 50 minutes old and never reaches Qwen after it has expired |

### 4.2 `MusiqlSectionWindows`

| | |
|---|---|
| Inputs | `audio_path: PATH`, `window_seconds: INT = 30`, `max_windows: INT = 6` |
| Outputs | `windows: PATH` (list), `prompts: STRING` (list), `labels: STRING` (list), all index-aligned via `OUTPUT_IS_LIST` |

ComfyUI runs `Qwen2_AQA` once for each list item and pairs `windows[i]` with `prompts[i]`.

**Segmentation** uses librosa only, at 22.05 kHz mono:
1. Compute beat-synchronous chroma and MFCC features.
2. Build a recurrence matrix with `librosa.segment.recurrence_matrix` and find section boundaries (spectral clustering on the recurrence graph, at roughly 4 to 10 segments).
3. Cluster the segments into repeat groups (A, B, C, …).
4. **Label with heuristics:**
   - first segment, if it is short or quieter than the median → `intro`
   - last segment → `outro`
   - the repeat group with the most occurrences and the highest mean RMS → `chorus`
   - other repeated groups → `verse`
   - a single-occurrence segment in the second half of the song → `bridge`
5. Pick windows: one per label (two for chorus, if the song has room under `max_windows`). Each window is `window_seconds` long, starting at the section onset. The outro window is the **last** `window_seconds` of the track, so the ending is captured.
6. **Fallback**: if there is no clear repetition (ambient, through-composed music, or tracks under 60 seconds), use fixed windows at 0%, 40% and the last 30 seconds, labelled `opening`, `middle` and `ending`.

A wrong label only gives a slightly mismatched prompt. Qwen still describes what it actually hears.

**Window addressing**: each window is the presigned URL with a media fragment appended, `url#t=<start>,<end>`. Fragments are not sent to the server and are not part of the S3 signature.

### 4.3 Questions (tuned)

Each window gets one generation per question, and the labels are emitted as `<section>/<question>`:

| Question | Asked on | Prompt |
|---|---|---|
| `voice` | every window | Describe the lead vocalist in one sentence: what their voice sounds like, how they deliver the words, and the emotion in it. |
| `beat` | every window | List the instruments and sounds behind the vocals, then the mood in three or four words. |
| `start` | `intro` / `opening` | Describe how the song starts: what you hear first and how the rest comes in. |

`voice` and `beat` also end with "Do not mention key, tempo, chords or notes."

**Findings from tuning** on Mac Miller, Rio Da Yung Og and Greta Van Fleet:
- One narrow question per generation separates artists consistently. `voice` gave the most stable descriptions ("smooth and velvety" vs "deep, gritty" vs "gritty, raw, raspy").
- Option lists in a prompt get repeated back. A prompt offering "cold open, fade-in…" got the answer "cold open, fade-in".
- A bare "describe this music" produces invented BPM, keys, chords and notes. That is the model's captioning-dataset habit, so every prompt bans it.
- Asking what makes a song unique or different produces invented instruments (a "flute") and marketing language.
- Asking how a song ends gives "fade-out" for every window, so it isn't asked. Ending type could be measured from the loudness envelope instead.
- Asking for lyrics only produces "can't make out the lyrics". Lyrics need a separate source.

---

## 5. Patch to `Qwen2_AQA`

The following was tested against ComfyUI's Python (librosa 0.11):
- `librosa.load("http://…")` **fails**. soundfile rejects the URL, and audioread's first backend raises `FileNotFoundError` on `open()`, so its ffmpeg backend is never tried.
- `librosa.load(io.BytesIO(requests.get(url).content))` **works**.

There is one hunk in `custom_nodes/ComfyUI_Qwen2-Audio-7B-Instruct-Int4/qwen2_audio_nodes.py`, where it builds `audios`. If `audio_url` is `http(s)`:
- split off the `#t=s,e` fragment
- fetch the URL without the fragment through a one-entry cache keyed by that URL, so the 4 to 6 windows of a track share one download
- call `librosa.load(BytesIO(...), sr=..., offset=s, duration=e-s)`

Local paths keep the existing behaviour.

---

## 6. Example graph

```
MusiqlTrackLoader(uri) ──PATH──▶ MusiqlSectionWindows ──windows──▶ Qwen2_AQA.source_audio_path
                                                      ──prompts──▶ Qwen2_AQA.text
                                                      ──windows──▶ MusiqlQualiaReport.windows
                                                      ──labels───▶ MusiqlQualiaReport.labels
Qwen2_AQA(keep_model_loaded=True) ──STRING──▶ MusiqlQualiaReport.qualia ──report──▶ (Preview Any / later: metadata writer)
```

`keep_model_loaded` must be `True`. Otherwise the 7B model reloads for every window.

`MusiqlQualiaReport` uses `INPUT_IS_LIST`, so it runs once with all the windows of a track. It outputs one labelled `STRING`, one line per window, e.g. `[chorus 42-72s] shouted hook, fast palm-muted riff, …`. It is an `OUTPUT_NODE`, so the graph executes even if nothing is connected after it. It is also where the database write-back will hook in.

---

## 7. Cost

Each track costs one download of about 10 MB per minute of WAV, held in memory, plus 4 to 6 Qwen calls. The segmentation features take a few seconds of CPU time per track.

---

## 8. Open questions

1. **Lyric accuracy.** Qwen2-Audio-7B transcribes sung vocals poorly. Lyric fragments should be stored as low-confidence. A Whisper-style speech-to-text pass on the verse and chorus windows would be the upgrade.
2. **Segmentation quality.** If the heuristic labels prove too noisy, the `allin1` pretrained structure model gives real intro/verse/chorus/bridge/outro labels, but it brings heavy dependencies (madmom, NATTEN, demucs).
3. **Merging.** How to turn the per-section text into track metadata: free text, a fixed tag vocabulary, or both. That determines the schema for the metadata-writer step.
