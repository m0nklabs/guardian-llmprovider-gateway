# Capture Record Schema — `guardian_capture_v1`

> Reference for consumers of Guardian's capture WAL (`data/capture/`): field
> semantics, on-disk layout, and the known pitfalls that motivated the
> 2026-08-30 capture-feedback round (items C1–C11). For ad-hoc querying use
> `scripts/capture_query.py` instead of writing throwaway scanners.

## Versioning

- `schema_name` (`guardian_capture_v1`) is the wire contract; readers must
  reject unknown names.
- `schema_version` bumps **additively** within the contract: fields are only
  ever added (or made more reliably present), never removed or renamed.
  Current version: **1.3.0** (2026-11-22). 1.0.0-era records remain readable —
  every later field is optional per record. History: 1.1.0 (2026-08-30,
  C1–C11 feedback batch), 1.2.0 (`degeneration_cutoff`), 1.3.0 (in-stream
  upstream error metadata `error_code` / `error_type`, issue #125).
- **#127 did not bump the version.** Populating `upstream_model` adds, removes
  and renames no field: the key already existed on every event and has always
  been `null`. Its *value* becomes available when the provider reports one —
  the "more reliably present" case the policy allows within a version, not a
  new optional field. Readers that handle `null` (all of them, since the field
  has never been anything else) are unaffected; a reader that needs to know
  whether a value is real checks for non-`null`, not `schema_version`.

## On-disk layout

| File | Meaning |
|---|---|
| `guardian_capture_current.jsonl` | **Active** file — plain JSONL, append + fsync per record. Safe to `tail -f` / stream with `jq` while the gateway writes it. |
| `guardian_capture_<epoch>_<seq>.jsonl.gz` | Rotated files — gzip-compressed on rotation (rotation by uncompressed size `max_file_bytes` or age `max_file_age_seconds`). |
| `guardian_capture_<epoch>_<seq>.jsonl.sha256` | SHA-256 sidecar over the final `.gz` bytes (integrity check for offline consumers). |
| `.capture_state.json` | Writer-internal rotation state. Ignore. |
| `media/` | Extracted binary image payloads, referenced (never embedded) from events. |

Legacy compatibility (pre-1.1.0 writer): the active file used to be a live
gzip stream (`guardian_capture_current.jsonl.gz`). On startup the current
writer renames such a file to a completed-style name as-is — it is never
appended to. Readers of legacy active files must tolerate a truncated final
gzip member (`EOFError` mid-stream); plain active files have no such hazard.

Retention is **infinite by operator decision** (2026-08-26): `retention_days: -1`,
`max_capture_bytes: -1` — cleanup is an offline/Keanu concern, not a gateway
timer. `guardianctl status` shows the configured retention and the
oldest/newest rotated file.

## Media files — the path contract (#169)

Binary image payloads are extracted out of the request messages into `media/`
and replaced by a reference block; the event never carries the bytes:

```json
{"type": "image_media", "image_media": {
    "path": "media/<request_id>_<idx>_<sha256><ext>",
    "sha256": "<hex>", "mime_type": "image/png", "size_bytes": 123,
    "width": 800, "height": 600
}}
```

`path` is relative to the capture root, so it resolves against the same root that
holds the JSONL files, and it moves with its segment into the archive.

**The name is a content address** — `app/capture/media.py:media_file_name` is the
single implementation, and it is the writer's contract that:

- **the same payload always maps to the same name.** A retry, a replayed request
  id, or the same image twice in one request reuses the stored file; the file is
  **not** rewritten, so no spurious duplicate and no truncation is involved.
- **two different payloads can never map to one name.** The name carries the
  SHA-256 of the bytes it holds — the same digest the reference records — so a
  second payload cannot take the first one's file and strand a `sha256` that can
  never resolve again.
- **an existing target is never truncated on faith — and, since #171, never
  truncated at all.** If a file is already at the target: byte-identical content
  is kept as stored (only the configured mode is re-applied, never a payload
  byte); a strict prefix of the payload — an interrupted write, or one still in
  progress — is completed by writing the missing tail at that offset; anything
  else is a payload this record does not describe, and the write is refused with
  `{"error": "write_conflict"}` instead of destroying the file. The record then
  says "this payload was dropped", not "two payloads were stored". Resuming
  rather than truncating is what lets two simultaneous writers of the same
  payload converge: they can only be writing the same bytes at the same offsets,
  so their writes commute, while a truncate would discard bytes the other writer
  may already have published under a reference it has returned.
- **a non-regular file at the target is refused, and refused *quickly*.** The
  decision and the write happen on one descriptor opened with `O_NOFOLLOW` and
  `O_NONBLOCK` and validated with `fstat`, so a symlink, FIFO, device or
  directory yields a fail-open error reference (`write_failed`) instead of being
  written through — and a FIFO cannot hang capture, which a blocking `open`
  would.

`idx` is the content-block index **within one message**, so it is not unique on
its own: before #169 two images at the same block index of different messages of
one request shared a file too, which the same content address now rules out.

**Error references carry no `path`.** `write_conflict`, `write_failed`,
`decode_failed` and `malformed_data_url` all describe a payload that is *not*
stored; no reader resolves them and no archiver moves anything on their behalf.

### Reader compatibility — old names keep resolving

Names written before #169 (2026-08-26 → 2026-12-04) are
`media/<request_id>_<idx><ext>` and are **not** migrated. Both consumers validate
a name structurally, never by shape — exactly one component directly under
`media/`, characters `A-Za-z0-9._+-`, no leading dot, at most 200 characters
(`scripts/archive_capture.py:safe_media_name`) — so old and new names resolve
identically, including in one segment that straddles the change:

- `scripts/archive_capture.py` — copies, verifies (against the reference digest,
  not the copy), lists in `SHA256SUMS` and deletes a media file together with its
  segment.
- `scripts/backfill_archived_media.py` — the one-off for media referenced only by
  segments that are already archived.

**Do not parse a media name.** It is an opaque key: treat it as a file name,
never split it for a request id, index or digest.

### The 5 171 files that can never be verified

The pre-#169 writer reused `media/<request_id>_<idx><ext>`, so a second payload
overwrote the first and the earlier record kept a `sha256` that no longer exists
on disk. Measured on the 2026-12-03 dry run: **5 171 of 11 311**
already-archived-reference media files (46 %) do not hash to the value their
reference records. **Those bytes are gone and cannot be recovered** — the record
survives, the payload does not. Neither tool moves or deletes them (that refusal
is deliberate: see `docs/HANDOFF.md` and issue #169), so an archiver run that
meets one still reports it and exits non-zero with `result=media-failed`; #169
stops *new* files from joining that set, it does not repair the old ones. The
archive therefore holds references that will never resolve, and must not be
described as complete.

## Event types

One inference request produces a small event sequence sharing one `request_id`:

| `event_type` | When |
|---|---|
| `request_received` | After auth + normalization, before routing (sequence 0). Carries the raw request messages and `request_parameters`. |
| `request_completed` | After a successful response (streaming or not). |
| `request_failed` | On a sanitized error path. |
| `request_cancelled` | On client disconnect/timeout. |

## Base fields (every event)

| Field | Type | Notes |
|---|---|---|
| `schema_name` / `schema_version` | str | Wire contract + additive version. |
| `event_id` | hex | SHA-256 of `{instance_id}|{request_id}|{event_type}|{sequence}`. |
| `event_type`, `sequence`, `request_id` | — | Identity/lifecycle. |
| `timestamp_utc` | ISO-8601 (ms, `Z`) | **Event-build time**: receipt time on `request_received`, completion time on terminal events. Kept for compatibility. |
| `started_at_utc` | ISO-8601 (ms, `Z`) | **1.1.0 (C1)** — wall-clock UTC when capture began tracking the request (≈ request receipt). On `request_received` it equals `timestamp_utc`. |
| `completed_at_utc` | ISO-8601 (ms, `Z`) | **1.1.0 (C1)** — present on terminal events; equals their `timestamp_utc`. Compute request duration as `completed_at_utc - started_at_utc`. |
| `guardian_instance_id`, `client_ref`, `endpoint`, `ingress_protocol`, `route_type`, `requested_model`, `resolved_model`, `capture_policy_version` | — | Context; `client_ref` is an HMAC of the key fingerprint (no keys in records). |
| `caller_request_id` | str ≤256 | **1.1.0 (C6)** — caller-supplied correlation id echoed from the configured inbound headers (`capture.correlation_headers`, default `["x-request-id"]`). Absent when the client did not send one. |
| `app_title` / `app_referer` | str ≤256 | **1.1.0 (C5)** — the client's `x-title` / `http-referer` headers when present (OpenRouter-style app attribution). Never fabricated. |
| `upstream_model` | str ≤128 \| **null** | **Provider-reported** served model id (issue #127) — what the provider says served the request, never what Guardian decided (`requested_model` / `resolved_model`). See the section below. |
| `provider`, `failover_group` | — | Routing metadata; see provider timing below. |
| `record_auth` | obj | Per-record HMAC-SHA256 (`{alg, key_id, mac}`) when `GUARDIAN_CAPTURE_RECORD_AUTH_SECRET` is set. MAC is computed over the line without the `record_auth` field. |

## `request_received` extras

- `request_messages` — raw messages (media extracted to files).
- `request_parameters` — the **full normalized parameter set** the client
  sent: `stream`, `stream_options`, `temperature`, `max_tokens` /
  `max_completion_tokens`, `tools`, `reasoning`, `stop`, `store`, …
  (**C7 note:** this field already contained the requested parameters; the
  external feedback that "requested parameters are not captured" came from
  scanning `request_completed` events only. Join on `request_id` to get them.)
- `queue_wait_ms`, `grammar_present`, `response_format_present`.

## `request_completed` extras

| Field | Type | Notes |
|---|---|---|
| `response_content` | str | Final assembled content (null when the model returned none). |
| `reasoning_content` | str | Reasoning channel, stored separately from content. |
| `tool_calls` / `tool_results` | list | As reported. |
| `finish_reason` | str \| **null** | **Always present since 1.1.0 (C4)** — `stop` / `length` / `tool_calls` / …; explicit `null` means "upstream did not report one". Before 1.1.0 the key was omitted when unknown — the historical reason truncated calls looked like "finish_reason not captured". |
| `native_finish_reason` | str | **1.1.0 (C4)** — provider-native stop reason (e.g. OpenRouter), when reported. |
| `prompt_tokens` / `completion_tokens` / `total_tokens` | int | Int-coerced defensively (C2 — see pitfalls). |
| `completion_tokens_details` | obj | **1.1.0 (C5)** — upstream usage details **as-is** (OpenAI/OpenRouter shape; contains `reasoning_tokens` — the exact reasoning token count). |
| `native_tokens_reasoning` / `native_tokens_cached` | int | **1.1.0 (C5)** — upstream native token accounting when reported. |
| `cost` | float | **1.1.0 (C5)** — upstream-reported cost when available. |
| `provider_name` | str | **1.1.0 (C5)** — the actual serving backend from the upstream response (e.g. `Baidu`, `Z.AI`), distinct from the configured `provider` (e.g. `openrouter`). |
| `error_code` | str ≤64 | **1.3.0 (#125)** — a provider error delivered **inside** an HTTP 200 stream (`{"error":{"code":502,…}}`). Provider-defined code, stringified (an integral `502.0` becomes `"502"`); a normal completion omits the key. Values longer than 64 chars, non-integral numbers, prose and payload-shaped strings are dropped rather than stored or truncated. When the error carries no retainable code/type, the stable Guardian value `upstream_stream_error` is recorded instead, so the failure is never invisible. |
| `error_type` | str ≤64 | **1.3.0 (#125)** — the provider-defined error type from the same in-stream error payload (e.g. `provider_error`). Omitted when the provider reported none. |
| `http_status`, `duration_ms`, `attempts` | — | `attempts` is the winning 1-based provider attempt on cloud routes. |
| `streamed` | bool | Compatibility flag — **the ingress leg** (client requested streaming). |
| `streamed_ingress` / `streamed_upstream` | bool | **1.1.0 (C8)** — explicit per-leg flags. |

`request_failed` adds `error_code` / `sanitized_message`; `request_cancelled`
adds `cancel_reason`. Terminal events also carry the 1.1.0 timing/correlation
fields.

`error_code` / `error_type` on `request_completed` are **metadata only**: the
provider's human-readable message is payload and is never stored, the raw
error object is never stored, and values must be identifier-shaped — leading
alphanumeric plus `A-Za-z0-9_.:-`, at most 64 characters. The rule is applied
to the **whole** value and **before** any length cap, so embedded JSON, URLs,
query strings, prose, and prose behind an identifier prefix
(`"sk-aaa… was rejected"`) are all rejected; an over-long value is dropped,
never truncated, because truncating first would strip exactly the suffix that
proves the prefix is not metadata. A fractional numeric code (`502.5`) is
dropped too: storing it would silently change the provider's code. This
distinguishes "the upstream answered with an in-stream error" from "the stream
was truncated" — before 1.3.0 both looked like `finish_reason: null` +
`incomplete: true`.

## `upstream_model` — provider-reported served model (#127)

`upstream_model` is **what the provider says served the request** — not what
the client asked for (`requested_model`), not what Guardian routed to
(`resolved_model`) and not the configured provider. It is populated on
`request_completed` only when the provider actually reported a usable value:

- **Non-streaming:** the top-level `model` of the upstream response body.
- **Streaming:** the top-level `model` of the upstream SSE chunks (OpenAI
  chat deltas) or of the nested `response` object (Responses-style events).
  The latest usable value wins; a provider that reports none leaves the field
  at `null`.
- **Cloud translation branches** (`/v1/messages`, `/v1/responses`): the
  client — and therefore the stream assembler — sees Guardian's client-facing
  model identity, not the provider's. Cloud forwarding sniffs the model from
  the **raw** upstream chunks and that value wins, so a translated stream can
  never present the requested identity as the served one. The sniffer applies
  the same latest-usable-wins rule as the assembler: every chunk is inspected,
  a later chunk without a usable model never erases an earlier value, and the
  cost is one extra JSON parse per upstream chunk while capture is on.

The key stays present on **every** event as before; on `request_received`,
`request_failed` and `request_cancelled` it is `null` (nothing had served the
request yet, or nothing did), and only `request_completed` can carry a value.

The value is a bounded model identifier, not free text and not an enum
member: it legitimately contains `/ . : - _` and digits
(`openai/gpt-4o-2024-08-06`, `anthropic/claude-4.5-sonnet`,
`openrouter/openai/gpt-4o:floor`). It is one token of at most 128 characters,
alphanumeric at both ends. Embedded JSON, addresses, query strings
(`k=v&x=y`), prose/whitespace and pure separator soup are dropped — they are
payload or an address, not a model id.

**Addresses are rejected structurally, not by a scheme list.** A deny-list of
schemes only ever loses the next scheme someone invents (`mailto:` was
followed by `file:`, then `tel:`/`sip:`), so the rule is shape-based:

- `@` may not occur at all — every contact address carries one
  (`sip:alice@example.com`, `mailto:alice@example.com`) and no model id needs
  it;
- a `:` is legal only **after** the first `/`. A model id is either plain
  (`openai/gpt-5.1`) or provider-qualified (`google/gemini-3-pro:free`,
  `openrouter/openai/gpt-4o:floor`), and in the qualified form the colon is a
  *variant* separator. Before the first slash a colon can only be an address
  scheme — `tel:15551234567`, `sip:…`, `mailto:…`, `file:/private/path`,
  `data:…`, `javascript:…`, `https://host` all fail that one rule, whatever
  the scheme is called;
- an empty path segment (`//`) is not a model id either.

**Deliberate cost, accepted 2026-11-22 (PR #128 review):** a provider-less tag
id — Ollama-style `qwen2.5-coder:32b`, `llama3.1:8b` — has a colon before any
slash, which no shape rule can tell apart from an address scheme, so it is
rejected and the event records `null`. Provider-qualified forms of the same
model (`openrouter/qwen/qwen2.5-coder:32b`) still record. Closing the address
class is worth more than naming a local tag: a provider-aware rule (trusted
local configuration vs. an unreliable upstream string) is a **later
improvement, not something half-built here**.

The rule is applied to the **whole** value before any length cap: an
over-long value is rejected, never truncated, so an identifier-shaped
credential prefix cannot survive as `upstream_model` (the PR #126 lesson).
Unknown stays `null` — the field is never inferred from `resolved_model`.

Before #127 the field was dead metadata (`null` on 71/71 completed events in
the production WAL at 2026-11-21) because no caller populated it; see issue
#127 for the evidence and the routing questions this answers (OpenRouter
cheapest-eligible selection, alias/prefix drift, and naming the model that
actually served an incident).

Verification after the next operator-approved restart:

```bash
# Served-model distribution of completed events (null = provider reported none)
jq -r 'select(.event_type=="request_completed") | .upstream_model // "null"' \
  data/capture/guardian_capture_current.jsonl | sort | uniq -c | sort -rn
```

## Provider field timing (C11)

`provider` is the *configured* cloud provider (e.g. `openrouter`). It is
resolved during forwarding, so:

- `request_received` (cloud): `provider` is `null` — nothing is resolved yet.
- `request_completed` / `request_failed` / `request_cancelled` (cloud):
  `provider` is populated per (winning) attempt since 1.1.0.

## Known pitfalls for consumers

1. **Completion-time timestamps.** Legacy 1.0.0 records only have
   `timestamp_utc`, which is the *completion* time on terminal events.
   External dashboards showing "request start" will disagree with the capture
   by exactly the request duration (a 39.7-min call lands 39.7 min earlier on
   a start-based dashboard). Use `started_at_utc` on 1.1.0 records.
2. **Int counters.** Token fields are ints in current and historical records
   (verified over the full production corpus — the reported `131072.0` float
   existed only *inside message content*, not as a field value). Filter on
   numeric values, not substrings; `capture_query.py --min-completion N`
   already does the right thing.
3. **Legacy truncated gzip.** Pre-1.1.0 active files are gzip streams that
   may lack a final member — read tolerantly (stop at `EOFError`, keep
   decoded lines) or use `scripts/capture_query.py` / `app.capture.gzip_reader`
   which handle plain and gzip layouts transparently.
4. **Epoch filenames.** Rotated file names use epoch seconds — do not parse
   them as record timestamps; sort by mtime.
5. **Missing ≠ null.** Optional fields are *omitted* when unknown
   (except `finish_reason` on completed events, which is explicitly `null`
   since 1.1.0).

## Querying

```bash
# All records for one client in a time window (tolerates every pitfall above)
./venv/bin/python scripts/capture_query.py --client a1adffde --since 2026-08-30T00:00:00Z

# Wasted-output scan: completions that produced tokens but no content
./venv/bin/python scripts/capture_query.py --empty-content-only --min-completion 1000

# Daily per-client/per-model rollup (calls, tokens, empty-content, cost)
./venv/bin/python scripts/capture_query.py --rollup daily --since 2026-08-28
```

Operational CLI: `scripts/guardianctl.py` (`status`, `files`, `rotate`,
`export`, …) shows capture config, retention, and WAL health.

## Verification

```bash
# Contract pin for every capture field, including the 1.3.0 in-stream
# upstream error metadata (`error_code` / `error_type`) and the
# provider-reported `upstream_model` (#127).
./venv/bin/python -m pytest tests/unit/ -k capture -q
```

The media path contract (#169) is pinned in `tests/unit/test_capture_media.py`
(the name shape, two payloads under one `(request_id, idx)` both resolving,
identical bytes reusing one file, a foreign file refused instead of truncated,
an interrupted write repaired) and in `tests/unit/test_archive_capture.py`
(old and new names resolving through `read_segment_media`, and one segment
carrying both shapes archived and backfilled end to end).

The streaming error path is pinned end-to-end in
`tests/unit/test_capture_stream_assembler.py` (error-only, error + `[DONE]`,
error mixed with content, unchanged tool-call stream),
`tests/unit/test_capture_schema.py`,
`tests/unit/test_capture_dispatch_contract.py` (absent-stays-absent on the
completed event) and `tests/unit/test_cloud_forwarding.py` (the production
cloud streaming path).

`upstream_model` is pinned in the same suites: stream chunks and
Responses-style events (latest usable wins, absent-stays-absent),
non-streaming bodies, the sanitiser contract and its adversarial values, and
the provenance rule that a translated cloud stream records the raw upstream
model rather than the client-facing identity.

## Related docs

- `docs/GUARDIAN_KEANU_CAPTURE_PLAN.json` — original capture contract.
- `docs/API_REFERENCE.md` — capture admin endpoints (`/api/capture/status`, `/api/capture/rotate`).
- `docs/ARCHITECTURE.md` — capture subsystem position in the request lifecycle.
