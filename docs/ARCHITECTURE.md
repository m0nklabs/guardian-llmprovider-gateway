# Guardian Architecture

## Current conceptual architecture

Guardian is the security, policy and traffic gateway between clients and
explicitly onboarded services, not only an LLM proxy or a single-host backend
controller. All supported client traffic to an onboarded service crosses
Guardian; this is not arbitrary URL forwarding or universal network interception.
Backend isolation, credential ownership and client egress policy are also needed
to prevent direct bypass.

The shared gateway core mediates identity, authorization, admission, destination
selection, resilience and observability; capability-specific adapters handle
protocol and operation semantics. This describes the architectural responsibility,
not a claim that every generalized policy mechanism is implemented. Existing
local/cloud LLM and TTS/STT paths provide the current service foundation. General
HTTP and tool/MCP adapters remain planned; service-wide policy and generalized
load balancing are partial. Existing ordered failover is not load balancing.
See the [roadmap baseline](ROADMAP.md#2-baseline-and-evidence) and delivery gates.

```text
Clients -> Guardian gateway -> capability/protocol adapter -> onboarded service
                             +-> LLM: local/cloud inference [present]
                             +-> speech: TTS/STT [present]
                             +-> general HTTP service [planned]
                             +-> tool/MCP endpoint [planned]
```

Guardian sits above the conceptual **`{provider}/{brand}/{service}`** namespace:
`provider` is the serving operator/platform, `brand` is the product or model maker
namespace, and `service` is the concrete application/API service/model. Existing
cloud `{provider}/{brand}/{model}` addresses are the LLM specialization, without
a mandatory `guardian/` prefix. An API is an interface/protocol; LLM is a
capability; an engine is the execution implementation; a bridge is a protocol
adapter. None is a competing address layer. The
[canonical naming contract](ROADMAP.md#service-naming-and-namespace-canonical-conceptual-contract)
preserves bare aliases, upstream IDs and adapter-specific forms and leaves
brand-absence policy unresolved; it does not introduce a generic resolver.

### Authority and quality contracts

Guardian owns **identity, authorization, traffic/routing policy, protocols,
request admission and telemetry**. Caretaker is the **authoritative lifecycle,
resource, readiness and recovery controller** for its managed backends. Guardian
may request an authorized target and decide whether a caller's request is
eligible; Caretaker decides whether and how host resources can realize that
request and reports observed readiness/refusal. Guardian must not run a competing
start/stop, resource-reservation or recovery controller. Legacy direct-management
compatibility paths are migration debt, not a general dual-controller boundary.

A richer desired/observed-state, resource and readiness integration is **planned**
in [roadmap Q4](ROADMAP.md#6-additive-product-quality-engineering-tracks) and
[Caretaker #24](https://github.com/m0nklabs/caretaker-llamacpp/issues/24), with its
[plan](https://github.com/m0nklabs/caretaker-llamacpp/blob/main/PLAN.md) as the
companion planning source. No new reservation API, lease format or generalized
service controller is specified as shipped here. The future contract must define
freshness, stale/unknown state, denial, cancellation, idempotency and recovery;
a missing or stale observation cannot become permission to overcommit resources.
Existing optional status/death-signal compatibility below is not that future
capacity contract and must not silently acquire new requirements.

The aspirational cross-platform gateway/router/proxy/logger/bridge mission is
qualified by the [planned quality tracks](ROADMAP.md#6-additive-product-quality-engineering-tracks):
separate OS/architecture/Python/backend support tuples, protocol conformance,
metadata audit distinct from opt-in raw capture, numeric baseline-derived budgets,
isolated faults/benchmarks, supply-chain/reproducibility evidence and bounded
innovation. Native Guardian support cannot be inferred from a remote backend.
No general HTTP/tool adapter or performance/support certification is added by
this architecture text. Close route-level authorization evidence gaps before
generalizing exposure; a protected dependency alone is not complete route coverage.
Use [LLM routing](LLM_ROUTER.md) for current model-routing contracts and
[the operator runbook](skills/operator-runbook.md) for deployment.

## Historical single-host architecture

> Legacy single-host architecture description. Several lifecycle, routing and
> configuration details below predate provider unification and Caretaker wiring;
> do not treat these sections as the current complete topology or full product
> definition. The [G0 baseline](G0_BASELINE.md) and
> [endpoint/auth matrix](G0_ENDPOINT_AUTH_MATRIX.md) completed G0 reconciliation
> in October 2026; that does not refresh every legacy paragraph below. G1 remains
> merged awaiting its live exit checks; later G and additive Q tracks retain their
> [roadmap status](ROADMAP.md). Statements such as "current" or "today" below
> refer to this historical view, not a freshly verified complete topology.
> The superseded G0-open pointer is preserved
> [verbatim in the archive](ARCHIVED_HANDOFFS.md#2026-11-18--superseded-product-roadmap-pointers-verbatim).

### Legacy overview

Guardian is not a thin API proxy. It is the control plane for a single shared
`llama-server` backend on a host where multiple GPU-heavy tenants compete for
the same VRAM budget.

The current runtime is built around three distinct scheduling layers:

1. `InferenceQueue` is the real hot-path admission gate for inference.
2. `ModelManager` owns backend start, stop, switch, unload, crash detection,
   and runtime argument generation.
3. `SchedulerManager` handles wall-clock maintenance windows for stopping or
   starting other systemd services.

Guardian also instantiates a `VramScheduler` object in proxy state, but the
current request hot path does not call `state.scheduler.acquire()`.
Operationally, the primary fence today is the single-slot inference queue plus
backend lifecycle control.

## Runtime Topology

| Surface | Port | Responsibility |
| --- | --- | --- |
| Guardian proxy | `11434` | Auth, queueing, protocol bridging, model switching, status, sessions |
| llama-server | `11440` | Actual inference engine, managed by Guardian |
| Guardian UI | `11437` | Dashboard, `/api/stats`, benchmark summary |

```mermaid
flowchart TD
    C[Clients] --> P[Guardian proxy :11434]
    P --> Q[InferenceQueue]
    Q --> M[ModelManager]
    M --> L[llama-server :11440]
    M --> CF[ComfyUI /free]
    P --> S[Status and metrics]
    UI[Guardian UI :11437] --> S
```

## 1. Request Admission and Queue Ownership

`app.proxy.queue.InferenceQueue` is Guardian's primary runtime lock.

### Authorization before admission

Authentication and authorization both happen in the single dependency every
protected route declares (`app/proxy/auth.py:verify_api_key`), before the
inference queue sees a request (G1-01,
[decisions/G1-01-privilege-scopes.md](decisions/G1-01-privilege-scopes.md)):

1. the caller's token is resolved from `Authorization: Bearer`, `x-api-key` or
   `api-key` against the key store (`config/guardian.keys.yaml`);
2. the matched FastAPI route **template** is looked up in
   `app/proxy/scopes.py:ROUTE_SCOPES`, the one declaration per route;
3. the key's scopes (explicit `metadata.scopes`, or the legacy grace-window
   default) are authorized against that requirement;
4. denial is a stable typed `403` naming the missing scope; an undeclared
   protected route is denied too (fail-closed), never admitted by default.

`admin` implies `operator`, `client` and `capture-export`; `operator` implies
`client`. The decision is per request, so a narrowing in
`config/guardian.keys.yaml` takes effect on the next request without a restart.
Routes that need no key (`/healthz`, the FastAPI docs routes and the dashboard
static assets) have no auth dependency and are declared `public` only so the
matrix stays complete. `GET /metrics` is **not** one of them: it carries model
names, queue depth and process state and requires the `client` scope
([#46](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/46)).

### What enters the queue

Queued inference endpoints:

- `POST /v1/chat/completions`
- `POST /v1/completions`
- `POST /v1/embeddings`
- `POST /v1/messages`
- `POST /api/chat`
- `POST /api/generate`

Non-inference routes stay outside the queue, including `GET /v1/models`,
`GET /v1/queue/status`, `/admin/*`, `/api/status`, `/healthz`, and `/metrics`.

### Queue behavior

- Queue depth is tracked with explicit request entries and FIFO waiting/active lists.
- Default concurrency is `1`, from `../config/settings.yaml`.
- Requests move through explicit states: `queued`, `running`, `cancelling`,
  `cancelled`, `completed`, `failed`, or `expired`.
- The configured `queue_timeout_seconds` (shipped default `1800`) is an
  enforced wait budget: a request that waits longer finalizes as `expired`
  with `cancel_reason: "queue_timeout"` and its client receives the typed
  `499 request_cancelled`. `0`/negative/`None` disables enforcement (an
  absent key falls back to the enforced `1800 s` default) and
  `GET /v1/queue/status` reports `queue_timeout_enforced` accordingly.
- Every queued response carries `X-Request-Id` and `X-Queue-Wait-Ms`.
- `GET /v1/queue/status` is intentionally not queued, so waiting clients can
  poll their position without making the congestion worse.
- `GET /v1/queue/requests/{request_id}` returns per-request lifecycle state,
  and `DELETE /v1/queue/requests/{request_id}` lets a client cancel a queued
  request or request cancellation of a running one.
- Guardian watches downstream disconnects while a request is queued or running
  and converts those into queue cancellation so a dead client cannot orphan the
  single backend slot.

### Why the queue matters

Guardian switches models inside the queue slot. That is the key correctness
property: model reloads and runtime mode flips cannot race an active inference
request because one request owns the backend at a time.

For streaming responses, the slot is held until the upstream SSE stream closes.
Release happens in the streaming finalizer, not when the first chunk is sent.

## 2. Routing and Runtime Selection

Guardian supports three routing dimensions:

1. protocol compatibility
2. model selection
3. runtime mode selection

### Protocol compatibility

Guardian exposes both:

- OpenAI-compatible `/v1/*`
- Ollama-compatible `/api/chat`, `/api/generate`, `/api/tags` and `/api/show`
  (`/api/version` is deliberately not served; see `docs/API_REFERENCE.md`)

Ollama requests are translated into OpenAI-style backend requests and then
translated back to Ollama-style responses.

### Model resolution

Guardian has two resolution layers:

**Local model resolution** — `ModelManager.resolve_model()` hot-reloads
`../config/models.yaml` aliases on each call (reads from disk, no restart
needed for alias changes). It resolves:

- exact model names
- configured aliases
- case-insensitive matches

**Cloud model resolution** — `ProviderRegistry.is_cloud_model()` checks
whether a model name belongs to a cloud provider. A model is cloud-hosted
when it matches:

1. **an explicit entry** in a provider's `models:` list (exact match wins)
2. **a namespace prefix** in that provider's `model_prefixes:` list (e.g.
   `anthropic/`, `nvidia/`, `openai/`)

This makes unlisted upstream model names routable without configuration —
`anthropic/claude-sonnet-4.5` is forwarded to OpenRouter even if it's not
in the explicit `models:` list. Prefix-based routing is **key-independent**:
no per-key credential linking is required. See `@docs/LLM_ROUTER.md`.

The `ProviderRegistry` does **not** hot-reload — it loads at startup, so
adding cloud models or prefixes to `settings.yaml` requires a restart.

### Runtime mode selection

Guardian treats text and vision as separate runtime shapes.

- If a request carries image input and the target model has an `mmproj`,
  Guardian can reload that same model into vision mode.
- If the model name stays the same but the requested runtime flips from text to
  vision, Guardian does a runtime reload instead of a logical model switch.
- Vision metadata is surfaced in `/v1/models` through `input_modalities`,
  `configured_input_modalities`, and the nested `vision` object.

Guardian also has an internal `model: auto` path that can prefer a
tool-friendly sibling profile when a model family ships both deep reasoning and
tool-oriented variants.

### Cloud routing

When a model is recognised as cloud-hosted (see model resolution above),
Guardian bypasses the local llama-server backend entirely and forwards the
request to the upstream provider (OpenRouter or NVIDIA NIM). This applies
uniformly across all inference endpoints (`/v1/chat/completions`,
`/v1/messages`, `/api/chat`, `/api/generate`).

Cloud streaming responses use the same `StreamProgressWatchdog` and
`_iter_sse_lines_with_watchdog` infrastructure as local streams, including
15-second SSE keepalive comments (`: guardian-keepalive`) to prevent client
idle timeouts on reasoning models. The Anthropic bridge path additionally
emits `event: ping` events for Claude Code's 5-minute idle window.

A **queued** local streaming request is handled differently from an upstream
stall: while it waits for a queue slot, Guardian opens the SSE response early
and emits a normal `queue` event (position and reason) plus an event-shaped
keepalive at the same heartbeat interval; keepalives continue after the slot is
granted until the first real upstream line, then the real stream is relayed
(`app/gateway/routing.py`, `app/gateway/streaming.py`, `app/proxy/queue.py`).
This early-open path covers the `/v1/*` streaming routes; Ollama
`/api/chat`/`/api/generate` streaming still blocks until a slot is granted.
After the first real upstream chunk, a silent local `/v1/*` upstream gets an
event-shaped keepalive each heartbeat (empty OpenAI chunk, Anthropic ping,
Responses `response.in_progress`) as well as the SSE comment heartbeat for
intermediaries, so mid-generation silence is covered end to end. On a local
`/v1/responses` stream the route owns one monotonic `sequence_number` counter
for injected and upstream Responses events, so an upstream that numbers from 0
cannot collide; the injected in-progress `response` object carries the full
schema field set (shared shape with the Responses bridge skeleton). Each stream's
completion log line records `end_reason`, `keepalives_emitted` and (for a
queued stream) `queue_events_emitted`; an early close before the first inner
chunk still emits exactly one summary.

See `@docs/LLM_ROUTER.md` for routing details and `@docs/ANTHROPIC_BRIDGE.md`
for the Anthropic↔OpenAI translation layer.

## 3. Backend Ownership and Model Lifecycle

`app.engine.manager.ModelManager` owns every backend transition.

### Backend contract

- Guardian writes the active backend command line to
  [../config/current_model.args](../config/current_model.args).
- [../scripts/start_llama.sh](../scripts/start_llama.sh) reads that file,
  sources the optional `config/current_model.env`, forces
  `CUDA_DEVICE_ORDER=PCI_BUS_ID`, and launches the official `llama-server`
  binary. `LLAMA_SERVER_BINARY` can pin a specific known-good official
  `llama-server` build without changing model profiles or tensor splits.
- Guardian starts and stops the backend with `sudo systemctl start llama-server`
  and `sudo systemctl stop llama-server`.
- Under F5 ([GATEWAY_MANAGER_SPLIT.md](GATEWAY_MANAGER_SPLIT.md)) the caretaker
  daemon owns lifecycle execution on the happy path; Guardian keeps the
  decisions and talks to it over the control API. The backend-death signal
  below is part of that split, not a second controller.

### Caretaker death signal (compatibility contract)

Guardian used to learn that the backend died through exactly one channel: the
**next** `POST /ensure` failing with `503 model_load_failed` and
`crash_details`. A crash or an OOM kill during a live-but-idle session was
therefore invisible until a request forced a reload — `/api/crashes` stayed
empty and nothing in `/api/status` said the backend had died
([#34](https://github.com/m0nklabs/guardian-llmprovider-gateway/issues/34)).

The two repositories now share an **optional** status contract:

- `GET {management_url}/status` MAY carry `last_death` — an object with at
  least `cause` (`oom` / `signal` / `exit_code`), `model` and an ISO-8601
  `timestamp`, plus optional `exit_code`, `signal`, `detail` and `event_id` —
  and MAY carry `backend_alive` (`true` / `false`) as the daemon's own current
  view of the process.
- Guardian consumes it where `/api/status` already reads backend state (never
  per inference request), records a reported death as a `CrashRecord` with
  `origin: "reported_death"` and the daemon's `cause`, and exposes
  `backend_state`, `backend_death` and `caretaker` on `GET /api/status`. The
  wire shape, every error case and the `backend_state` derivation order are in
  [API_REFERENCE.md](API_REFERENCE.md#caretaker-death-signal-the-contract-guardian-consumes).

The compatibility rules are the point of the contract, so they are stated here
as well:

1. **Nothing is required.** A caretaker that predates the field (or omits it
   for a given response) behaves exactly as before: no record, no extra
   requirement, no behaviour change. There is no new required field and no hard
   dependency on the daemon for `/api/status` to answer.
2. **Unknown is not alive.** A status read that fails, times out, returns a
   non-200 or a malformed record is reported as `unavailable`/`malformed`
   (`caretaker.death_signal`/`reachable`) and never counts as an alive claim:
   with a failing probe the state is `"unknown"`. The alive verdict requires
   the direct `/health` probe, so it can never be *created* by a failed read —
   and a backend that still answers `/health` keeps reading `"alive"` even when
   the daemon is gone, which is the documented "daemon died, llama-server
   survived" case rather than a health claim by proxy.
3. **A death is history, not a liveness claim.** `backend_death` keeps the last
   observed death across a later successful reload (so `/api/status` can show
   *why* the backend died earlier), while `backend_state` returns to `alive`
   once the probe answers again. A daemon asserting `backend_alive: false`
   overrides a probe that still answers, and a daemon claiming `alive` that the
   probe contradicts fails closed to `unknown`.
4. **Provenance is explicit.** `CrashRecord.origin` separates a load failure
   from a reported death and `CrashRecord.cause` is set only by a reporter that
   knows why. Guardian never invents a cause for a load failure.

Producing the signal is the caretaker's half of the split and lives in
`m0nklabs/caretaker-llamacpp` (watchdog start-up and OOM/crash reporting are
open handoff items in [HANDOFF.md](HANDOFF.md)). Guardian ships the seam, the
recording and the fail-open consumption; it does not fake a signal the daemon
does not send.

### Switch/load flow

```mermaid
sequenceDiagram
    participant Client
    participant Guardian
    participant MM as ModelManager
    participant C as ComfyUI
    participant LS as llama-server

    Client->>Guardian: queued inference or /admin/load
    Guardian->>Guardian: queue.acquire()
    Guardian->>MM: load() / switch_model()
    MM->>LS: stop
    MM->>MM: write current_model.args
    MM->>C: POST /free
    MM->>LS: start
    MM->>LS: poll /health
    MM->>Guardian: backend ready or crash
    Guardian->>LS: proxy request
    LS-->>Guardian: response
    Guardian->>Guardian: queue.release()
    Guardian-->>Client: response + queue headers
```

### Startup and verification

Proxy startup does not block on model verification.

- `lifespan()` writes `guardian.pid`, cleans up stale listeners when possible,
  and binds `:11434` immediately.
- Backend verification runs in the background.
- `/api/status` exposes the live startup state, generation counter, owner,
  requested target, and effective model.

### Pinning and switch policy

`../config/models.yaml -> guardian` provides:

- `pinned_model`: force a single model family
- `switch_allowlist`: limit who may trigger model changes
- `idle_unload_minutes`: free VRAM after inactivity

These checks are enforced inside `switch_model()` before the backend is touched.

## 4. Dynamic Resource Fencing

Guardian's active resource fence is a combination of:

- the single-slot inference queue
- backend stop/start sequencing
- ComfyUI VRAM release requests
- idle unload
- crash-aware load recovery

### Cooperative ComfyUI integration

Before every load or switch, `ModelManager._free_gpu_memory()` calls:

```json
POST http://127.0.0.1:8188/free
{
  "unload_models": true,
  "free_memory": true
}
```

This is a narrow but important integration contract:

- ComfyUI is asked to unload its models and free memory
- Guardian waits briefly for CUDA memory to drop
- ComfyUI stays alive and can rehydrate itself on the next workflow
- Frigate is never touched

What Guardian does not currently do:

- it does not subscribe to ComfyUI job state
- it does not automatically pause a ComfyUI render queue
- it does not implement a cross-service scheduler that times LLM work against
  image jobs

The implemented behavior is still valuable: Guardian fences the LLM side before
starting a heavyweight backend runtime instead of blindly assuming VRAM is free.

### Idle unload and auto-reload

The idle watcher runs every 60 seconds and unloads `llama-server` only when:

- `idle_unload_minutes` is configured
- the backend is still loaded
- `active_requests == 0`
- `InferenceQueue` has no active or waiting work

The next queued inference request can auto-reload the model before proxying the
user request.

## 5. Asymmetric Tensor Splitting on Mixed GPUs

Guardian treats tensor split as a host-specific calibration problem.

### Static runtime configuration

Every model entry can declare:

- `context`
- `ngl`
- `tensor_split`
- `mmproj`
- optional `vision_context`, `vision_ngl`, `vision_tensor_split`

Those values are written directly into `current_model.args` as
`--tensor-split a,b` and `--mmproj ...`.

### Why the split logic is host-specific

This host is not symmetric. One card has less headroom than the other, so a
nice-looking `0.50,0.50` split is not automatically a good split.

Guardian's finetune v2 telemetry therefore measures three separate truths:

1. the requested split from the candidate
2. the effective split written to `current_model.args`
3. the backend allocation bucket observed from live `llama-server` VRAM usage

`app.tweaker.finetune_v2_telemetry` re-keys `nvidia-smi` telemetry into the
same llama/CUDA ordering enforced by `CUDA_DEVICE_ORDER=PCI_BUS_ID`. That keeps
split decisions stable across reboots and `nvidia-smi` index drift.

### Directional split search

Finetune v2 does not stop at the first non-OOM split.

- If cross-GPU free VRAM delta is above 5%, the runner queues same-shape split
  follow-ups.
- Large imbalances step by 5%, medium by 2%, fine by 1%.
- If the target GPU is already too tight, coarse shifts are skipped and the
  runner falls back to smaller local steps.
- If two adjacent effective splits land in the same backend allocation bucket,
  the runner keeps stepping in the same direction instead of snapping back to
  `0.50,0.50`.

That behavior is what lets Guardian calibrate asymmetric splits such as the
current Qwen 3.6 `0.36,0.64` and `0.46,0.54` profiles.

## 6. Recovery Loops and Crash Handling

Guardian includes several recovery layers beyond the normal queue.

### Connect-error recovery

If the proxy cannot reach `llama-server` while forwarding `/v1/*`, Guardian can
attempt one backend reload and then retry the request once.

### Health wait and crash-loop detection

After a load or switch, `ModelManager._wait_for_health()` polls `/health` for up
to 120 seconds and also checks:

- `systemctl show llama-server --property=NRestarts`
- `systemctl is-failed llama-server`

If the backend keeps restarting or enters failed state, Guardian records a
crash entry with:

- timestamp
- model name
- summarized error message from `journalctl`
- exit code
- runtime config snapshot

The last 50 crashes are kept in memory and surfaced through `/api/crashes`.

### Post-switch verification

After a successful load, Guardian verifies that the backend process is actually
running the expected model path. That closes the loop between config intent and
live backend state.

## 7. Observability Surfaces

Guardian splits operator visibility across the proxy port and the UI port.

### On `:11434`

- `/api/status`: backend health, current model, startup state, switch state,
  queue state, proxy listener info, security policy, routing hints, scaler
  config summary
- `/v1/queue/status`: queue depth, active requests, client position
- `/metrics`: Prometheus scrape target
- `/api/crashes`: crash history
- `/v1/models`: public model metadata, context fields, vision status

### On `:11437`

- `/`: static dashboard UI
- `/api/stats`: aggregate GPU stats, cached model info, API usage snapshot
- `/api/benchmark`: read-only summary of historical benchmark state

`ApiUsageTracker` persists dashboard usage data to
[../data/api_usage_state.json](../data/api_usage_state.json), so request
counters and top-client summaries survive Guardian restarts.

## 8. Advisory and Secondary Components

Not every class in the repo currently sits on the hot path.

### `VramScheduler`

`state.scheduler` tracks model-size-based VRAM accounting and is surfaced in the
UI path, but the active request path does not currently acquire or release it.
Do not confuse it with the real admission lock; that is still
`InferenceQueue`.

### `DynamicScaler`

The scaler is exposed through `/api/scaler`, `/api/scaler/reset`, and
`/api/scaler/recommend`. In current code it acts as an advisory control surface
and config store, not as a mandatory request-body mutator on every inference
call.

### `RequestOptimizer`

The optimizer still reads historical benchmark artifacts, but it is not part of
the current inference hot path. Benchmark start and stop on the UI port return
`410 Gone`, and the old broad-sweep benchmark runtime lives under
`app/tweaker/legacy/`.

## 9. Maintenance Window Scheduler

`SchedulerManager` is separate from inference queueing.

- It reads `benchmark.schedule` and `services_to_stop` from
  [../config/global.settings.yaml](../config/global.settings.yaml).
- Its authority over host units is opt-in (`services_control.enabled`, default
  `false`, issue #147): with the switch off it runs no systemd command at all —
  not for stop, not for start — and logs one refusal line per window transition.
  The repository's stop list is empty on purpose: host service names are
  host-local configuration, and this file is what smoke tests and throwaway
  roots copy.
- With the switch on, a configured name is resolved against systemd's unit load
  path before anything runs, template instances (`worker@blue` via
  `worker@.service`) included. A `not-found` unit, a `masked` unit or an
  unresolvable symlink is skipped with a warning that names it; only a loadable
  unit is acted on.
- During the configured window, it stops the listed services.
- Outside that window, it starts them again.

Current code no longer launches a benchmark suite from this loop. The scheduler
is strictly a service start/stop automation path.

## 10. Current Boundaries

These are intentional or current-state limits that docs should not overclaim:

- Guardian runs one inference slot at a time by design.
- There is no built-in token-bucket or per-client rate limiter.
- The dashboard is auth-gated and bound to `127.0.0.1` (commit `6b46f46`); its
  read-only `/api/*` GETs (`/api/stats`, `/api/keys`, `/api/cloud/catalog`,
  `/api/benchmark`) require scope `operator`, and its mutating controls require
  `admin`, since 2026-12-09 (`docs/decisions/G1-01-privilege-scopes.md`).
- Privilege scopes are enforced per route (`app/proxy/auth.py:verify_api_key` +
  `app/proxy/scopes.py:ROUTE_SCOPES`). Keys without an explicit
  `metadata.scopes` list stay fully privileged only until
  `auth.scopes_enforced_after` (`config/global.settings.yaml`).
- ComfyUI integration is cooperative VRAM release, not full cross-service job
  orchestration.
- Historical benchmark helpers still exist, but they are not the live runtime
  tuning path.
