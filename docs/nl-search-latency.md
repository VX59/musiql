# NL Search: Latency (Prompt Cache and Short Track IDs)

> Status: **implemented** (prompt v7). Changes the agent described in [nl-search.md](nl-search.md); the tools from [nl-search-tags.md](nl-search-tags.md) are affected too.

An NL search takes **37–62 s** (the last 8 jobs in `nl_search_log`). This doc explains where that time goes and makes two changes that should bring a typical search down to roughly 10 s.

---

## 1. Where the time goes

Measured from `nl_search_log` (prompt v4–v6, Qwen3-4B on llama.cpp) and the llama-server log:

| Part | Time per search |
|---|---|
| Python tools (SQL, pgvector) | 16–109 ms |
| LLM **reading** its input: about 5,000 tokens per call, 2–3 calls per search | about 30–45 s |
| LLM **writing**: 160–280 tokens at about 18 tokens/s | about 9–15 s |

The model is **not** reloaded per search. llama-server loads it once at startup. All the time is spent reading and writing tokens.

**How the prompt cache works.** After reading a prompt, llama.cpp keeps the result (the KV cache) in a slot. When the next request **begins with the same tokens**, it reuses that part and only reads what's new. The llama-server log shows the difference:

| Case | Tokens read | Time |
|---|---|---|
| Cache hit (task 39497) | 60 | 0.38 s |
| Cache miss (task 39823) | 5,204 | 21 s |

The cache only matches a **prefix**. Its value comes from the first point where two prompts differ, and everything after that point is read again.

---

## 2. Problem 1: the timestamp breaks the cache

`build_system_prompt(now)` puts `Current date and time: 2026-12-07T10:00 (Sunday)` on the third line of the system prompt. The Qwen3 chat template places the tool schemas **after** the system prompt text. This order was confirmed with llama-server's `/apply-template`:

```
<|im_start|>system
You are the search assistant …
Current date and time: 2026-12-07T10:00 (Sunday)   ← changes every minute
Rules: 1. … 11. …                                  ┐
# Tools                                            │ ~5,000 tokens, identical in
<tools> {search_tracks …} {search_by_tags …} …     ┘ every search, re-read anyway
<|im_end|>
<|im_start|>user
similar to lately<|im_end|>
```

A search that starts in a different minute from the previous one matches the cache only up to the timestamp. The roughly 5,000 tokens after it are read again, which costs about 20 s on the current hardware.

### Fix: move the timestamp into the user message

- `build_system_prompt()` no longer takes `now`. The system prompt and tool schemas become byte-identical for every search and every user. They change only when the code changes (`PROMPT_VERSION`, the tool set, `labels.py`), and at that point one cold read is expected.
- `_run_agent` sends the user message as:

  ```
  similar to lately

  (Current date and time: 2026-12-07T10:00-05:00, Sunday)
  ```

  The query goes first so the model reads the request before the context.
- The system prompt line becomes: *"The current date and time are given at the end of the user's message."*
- The structured-output retry (`RETRY_FINAL_MESSAGE`) is appended after the original messages, so it doesn't touch the prefix either.

**What else can still evict the cache:** another request using the same llama-server slot, such as the tagger's lyric calls. That is handled on the server with `-np 2 --kv-unified`, which uses no extra memory ([§7](#7-related-server-settings)). It is independent of this change.

---

## 3. Problem 2: track URIs are expensive to read and write

Counted with llama-server's `/tokenize`:

| Text | Tokens |
|---|---|
| `record:y11g47KkZccLVAuXsIqJRA` | 20 |
| `record:y11g47KkZccLVAuXsIqJRA\|Lately\|Mike Sherm\|Lately\|2022\|77` (one result row) | 38 |
| `t3` | 2 |

Random base64 is the worst case for a tokenizer. As a result:
- **Writing:** a final answer of 10 URIs is about 200 tokens, roughly 11 s at 18 tokens/s. That is most of the answer.
- **Reading:** the URI is about half of every result row, so a 15-row result spends about 300 tokens on URIs.
- **Correctness:** long random strings are also what the model invents (`spotify:track:…`, `record:0000…`). The v5 grammar patterns only make sure an invented URI is well formed.

### Fix: per-job short IDs

The LLM never sees a URI. Each search keeps a table that gives every catalog object it shows the model a short id:

| Kind | Id | Example |
|---|---|---|
| Track (`record:`) | `t<n>` | `t1`, `t2`, … |
| Album (`album:`) | `al<n>` | `al1` |
| Artist (`artist:`) | `ar<n>` | `ar1` |

- **Stable within a job:** the same URI always gets the same id, however many tool results it appears in. Duplicate detection (rules 3 and 4b) keeps working.
- **Assigned in order of first appearance**, starting at 1, separately for each kind.
- **Never shared across jobs.** `t3` means nothing outside the job that issued it. That is fine, because the user never sees ids.

#### Where ids are swapped

The tools keep working with real URIs internally; their SQL doesn't change.

```
LLM ── tool call {seed_ids: ["t3"]} ──▶ tool: _uri(ctx, "t3") → URI ──▶ SQL (unchanged)
LLM ◀── "t7|Bandemic|OHGEESY|…" ─────── middleware: URIs → ids ◀── "record:40Op…|Bandemic|…"
```

- **Outgoing results go through `ToolTraceMiddleware`, in one place.** Every URI in the tool's text is replaced with its id, using a URI regex over the whole text, not just the first column. That also covers the `note: seed is 'Lately' by Mike Sherm (record:…)` line and the other-match candidates, which also fixes the v6 gap where URIs in notes couldn't be returned.
- **Incoming arguments are resolved inside each tool**, with `_uri(ctx, id)`.
  - This was planned for the middleware, using `ToolCallRequest.override`, but it can't go there. The argument schema both drives the llama.cpp grammar and is what pydantic validates arguments against before the tool runs. So the arguments must still be ids at validation time, and swapping them for URIs earlier would make them fail the id pattern.
  - An unknown id (for example `t99` when only `t1`–`t15` were issued) raises `ValueError("unknown id t99. Use ids from earlier tool results.")`. The middleware returns that to the model as an error result before any SQL runs.
- **Seen set:** `ctx.seen_uris` is replaced by the id table itself. An id is "seen" exactly when it was issued.

#### State: `JobContext.refs`

```python
@dataclass
class RefTable:
    to_id: dict[str, str]  # "record:40Op…" -> "t7"
    to_uri: dict[str, str]  # "t7" -> "record:40Op…"
    counters: dict[str, int]  # "t" -> 15, "al" -> 2, "ar" -> 1

    def ref(self, uri: str) -> str: ...  # assigns if new
    def resolve(self, ref: str) -> str | None: ...
```

It replaces `JobContext.seen_uris`. It lives only for the job, in the worker process, like the rest of `JobContext`.

#### Renamed arguments and schemas

Arguments are renamed so the name matches what the model has to write. Grammar patterns replace the v5 URI patterns:

| Tool | Before | After | Pattern |
|---|---|---|---|
| `search_similar` | `seed_uris` | `seed_ids` | `^t[1-9][0-9]{0,3}$` |
| `sample_from_my_model` | `seed_uri` | `seed_id` | same |
| `get_album_tracks` | `album_uri`, `after_track_uri` | `album_id`, `after_track_id` | `^al[1-9][0-9]{0,3}$`, track pattern |
| `get_artist_tracks` | `artist_uri` | `artist_id` | `^ar[1-9][0-9]{0,3}$` |
| `NLSearchResult` (final answer) | `uris` | `ids` | track pattern |

`seed_title` / `seed_artist` from v6 stay. They are still the main way to seed from a song the user names.

#### Output format

The first column of every row is the id:

```
id|title|artists|album|year|duration_s|distance
t7|Bandemic (E.D.D.)|OHGEESY|Bandemic (E.D.D.)|2020|116|0.090
```

`count_rows`, `extract_uris` (renamed `extract_ids`) and the `trim_history` summaries match the id pattern instead of `URI_RE`.

#### Validation (changes to nl-search.md §7.2)

`validate_and_hydrate` gets `ids`, resolves each one through `ctx.refs`, and then runs the existing rules on the URIs:

| # | Rule | Change |
|---|---|---|
| 1 | Matches the id pattern | Was the URI pattern. Still rejected as `invalid_format` |
| 2 | Was issued in this job | Was "appeared in a tool result". An id the table doesn't know is `not_seen` |
| 3, 4, 4b, 5 | duplicate, not_found, same_song, over_cap | Unchanged, applied to the resolved URIs |

The rejected entries record both: `{"id": "t99", "uri": null, "reason": "not_seen"}`.

#### Logs and trace stay readable

- `NLSearchLog.result_uris` keeps real URIs, resolved before writing.
- Trace `result_preview` and tool-call `args` show what the model saw, which is ids. So that a logged job can still be read, the `validate` trace entry adds `refs: {"t1": "record:…", …}` for every id issued in the job.
- The frontend's `progress` phrases use only the tool name and text arguments ([MainView.svelte](../musiql-desktop/src/components/MainView.svelte) `TOOL_PHRASES`), so they aren't affected.

#### Prompt (v7)

- **Rule 2:** "Only return track ids (`t1`, `t2`, …) that appeared in tool results. Never invent or edit an id."
- **Rules 8, 9 and 10:** say `id` / `ids` instead of `uri` / `URIs` (`after_track_id`, `ids`, `seed_ids`).
- **Timestamp:** the line from [§2](#2-problem-1-the-timestamp-breaks-the-cache).
- `PROMPT_VERSION = "v7"`.

---

## 4. Expected effect

Estimates for a typical two-call search ("similar to lately"), assuming the cache isn't evicted by other traffic:

| Step | Now | After |
|---|---|---|
| Call 1: read the prompt | ~5,000 tokens, ~20 s when the minute changed | ~60 new tokens, < 1 s |
| Call 1: write the tool call | ~30 tokens, ~2 s | about the same |
| Call 2: read the tool result | ~600 tokens, ~2.5 s | ~330 tokens, ~1.5 s |
| Call 2: write the final answer | ~250 tokens, ~14 s | ~60 tokens, ~3.5 s |
| **Total** | **~40–60 s** | **~7–10 s** |

If another request evicts the cache, add one cold read (about 20 s) to that search.

---

## 5. Verification

1. **Prefix is stable:** render the full prompt twice, a minute apart (`/apply-template` with the real tools). The texts must be identical up to the user message.
2. **Cache hits in practice:** run three searches more than a minute apart. In the llama-server log, the first call of each search should show `prompt eval … / <~100 tokens`, not about 5,000.
3. **Ids end to end:** replay the §10 queries from [nl-search-tags.md](nl-search-tags.md#10-verification), plus "similar to lately" and "play music i can smoke big blunts to".
   - Every `result_uris` entry is a real URI.
   - The `validate` trace has a `refs` map.
   - `completion_tokens` in the `llm` trace entry drops to about a third.
4. **Unknown id:** call `search_similar(seed_ids=["t99"])` directly. It returns the unknown-id error, and the tool never runs.
5. **Timing:** compare `elapsed_ms` in `nl_search_log` for v6 and v7 on the same queries.

---

## 6. Changes by file

| File | Change |
|---|---|
| `nl_search/context.py` | `RefTable`; `JobContext.refs` replaces `seen_uris` |
| `nl_search/formatting.py` | Id patterns and regexes; `TRACK_HEADER` first column is `id`; `extract_ids` and `count_rows` on ids; helper that rewrites URIs in text to ids |
| `nl_search/tools.py` | `ToolTraceMiddleware` turns URIs in results into ids; tools resolve id arguments with `_uri`; renamed id arguments with patterns |
| `nl_search/validator.py` | `NLSearchResult.ids`; resolve ids, then the existing rules; `refs` in the trace entry |
| `nl_search/agent.py` | Timestamp in the user message; `trim_history` summaries use ids; retry text says `ids` |
| `nl_search/prompt.py` | v7: no `now` parameter; rules 2, 8, 9 and 10 use ids |
| `docs/nl-search.md` | §6 row format, §7.2 rules, §8 prompting: point here |

---

## 7. Related server settings

These aren't part of this change, but they decide whether the cache survives between searches. See the discussion of the user's `llm.yaml`; the node has about 3.9 GB, so the current args are deliberate:
- **`-np 2 --kv-unified`** (still to decide): a second slot shares the same 8192-token cache, so the tagger's lyric calls don't overwrite the agent's cached prompt. It uses no extra memory.
- **Generation speed:** about 18 tokens/s is low for a 4B Q4 model. Worth checking that all layers are actually on the GPU (`offloaded N/N layers to GPU` in the startup log).

---

## 8. Results after implementation

Measured with the real llama-server (Qwen3-4B, `-np 1`):

**Prompt cache.** The same system prompt and tools were sent three times, with timestamps an hour apart:

| Request | Prompt tokens read | Reused from cache | Time |
|---|---|---|---|
| First request after the prompt changed (cold) | 5,809 | 38 | 35.5 s |
| Next requests | 45 | 5,803 | 0.4 s |

**Full agent:**

| Query | Before (v6) | After (v7) | Completion tokens |
|---|---|---|---|
| "similar to lately" | 45–62 s | 10.9 s | 264 → 108 |
| "play some songs by mike sherm" | — | 11.0 s (3 LLM calls; the artist-id round trip works) | 122 |
