# Per-provider configuration files — plan (2026-08-26, IMPLEMENTED)

> Status: **implemented** (2026-08-26, PR #3 / issue #1 phase F2).
> Goal achieved: one configuration file per provider instead of the current
> defaults/overrides split between local and cloud settings. The
> local/cloud distinction is then visible in the **provider name**
> (`ai-kvm2-local`, `windows-gpu-local` vs `openrouter`, `google`, …).
> See `docs/CONFIG_SCHEMA.md` (migration table) for the final state.

## Current situation (verified 2026-08-26)

| File | Content | Problem |
|---|---|---|
| `config/providers.settings.yaml` | provider defaults: base_url, api_key, timeout, model_prefixes, enabled | separate from its overrides |
| `config/providers.overrides.yaml` | per-provider overrides: catalog_url, catalog_allowlist (nvidia 40) | overrides live apart from the provider |
| `config/models.local.settings.yaml` | local registry: 23 models (path, context, ngl, kv_type, tensor_split, extra_args, switch policy) | separate from the local provider |
| `config/models.cloud.overrides.yaml` | per-model: context_window + model_defaults (max_tokens/temperature/top_p/seed) for cloud | separate from the cloud providers |
| `config/global.settings.yaml` | cross-cutting: proxy, queue, capture, failover, scaler, grammar, services, benchmark | stays (not provider-bound) |
| `config/guardian.keys.yaml` | named API keys | stays (not provider-bound) |

Readers running on this layout: `app/paths.py` (path helpers),
`app/config_loader.py` (deep-merge providers.settings + overrides),
`app/proxy/providers.py` (`_load_settings_config`, derives context_overrides
from `models.cloud.overrides.yaml`), `app/engine/manager.py` +
`app/local_inference/models.py` (models.local), `app/gateway/context_metadata.py`
+ `app/cloud_inference/routing.py` (context_window / model_defaults via
`get_override`), plus `scripts/*` via `local_models_file()` /
`models_cloud_overrides_file()`.

## Target layout

```
config/
├─ global.settings.yaml          # cross-cutting (unchanged)
├─ guardian.keys.yaml            # keys (unchanged)
└─ providers/                    # NEW: one file per provider
   ├─ ai-kvm2-local.settings.yaml    # = former models.local.settings.yaml
   │                                 #   + local provider block (base_url, management_url)
   ├─ windows-gpu-local.settings.yaml     # Windows host (later, same shape)
   ├─ openrouter.settings.yaml       # base_url + api_key + prefixes + catalog_url
   │                                 #   + realtime_url + per-model overrides
   ├─ nvidia.settings.yaml
   ├─ google.settings.yaml
   ├─ openai.settings.yaml
   ├─ poolside.settings.yaml
   └─ groq.settings.yaml
```

**Shape of a provider file** (everything for that provider in one place):

```yaml
# openrouter.settings.yaml
enabled: true
base_url: https://openrouter.ai/api/v1
api_key: ${OPENROUTER_API_KEY}
realtime_url: https://openrouter.ai/api/alpha/realtime
timeout_seconds: 1200
service_tier_policy: lowest_cost  # OpenRouter-only; see CONFIG_SCHEMA.md §4c
model_prefixes: [anthropic/, openai/, …]
catalog_url: /models/user
catalog_discovery: true       # false = opt out of /models discovery (no HTTP request)
models:                       # per-model overrides (was models.cloud.overrides.yaml)
  deepseek/deepseek-v4-flash-0731:
    context_window: 1048576
  gpt-4o:
    max_tokens: 4096
    temperature: 0.7
```

```yaml
# ai-kvm2-local.settings.yaml
enabled: true
base_url: http://127.0.0.1:11440/v1
management_url: http://127.0.0.1:11441   # manager contract (later; see GATEWAY_MANAGER_SPLIT.md)
local: true                               # explicit marker (next to the name suffix)
models:                       # was models.local.settings.yaml
  llama3.2-3b:
    path: /home/flip/models/llama3.2-3b.gguf
    total_layers: 28
    context: 131072
    ngl: 99
    kv_type: f16
    grammar_decoding: true
  …
```

### Catalog discovery opt-out

Cloud providers are probed at `base_url + catalog_url` (default `/models`) to
build the dynamic model catalog. A provider that cannot enumerate models — for
example a speech-only provider with a `speech_adapter` and no `/models`
endpoint — sets `catalog_discovery: false`. The catalog refresh then performs
no HTTP request for that provider, its catalogue stays empty (a persisted cache
entry is ignored) and no fetch-failure warning is repeated on every interval.
Omitting the key keeps discovery enabled. Contract and validation:
`docs/CONFIG_SCHEMA.md` §4.

### Realtime WebSocket endpoint

A provider opts into `WEBSOCKET /v1/realtime` by declaring `realtime_url`, an
`http(s)` URL that Guardian converts to `ws(s)` and dials with the provider API
key after the destination-policy check (validated address pinned, Host/SNI
preserved). Only `openrouter` currently declares one. Providers without the
field refuse the route with `realtime_not_supported`; see
`docs/CONFIG_SCHEMA.md` §16 and `docs/API_REFERENCE.md` for the client
contract.

**Overrides disappear as a separate file** — the defaults/overrides merge
layer is dropped; one file is the truth. Secrets stay `${VAR}` in the file.
Optional later: a `*.overrides.yaml` per provider alongside it for
environment-specific deltas, but not now.

## What changes in the code (estimate, NOT started)

1. **`app/paths.py`**: `PROVIDERS_DIR = CONFIG_DIR / "providers"`,
   helpers `provider_settings_file(name)` + `provider_names()` (scan
   `*.settings.yaml`); `local_models_file()` still exists but resolves to
   `providers/ai-kvm2-local.settings.yaml` (compat for scripts/tests).
2. **`app/config_loader.py`**: deep merge of two files → directory scan
   (one dict per provider, no merge layer anymore).
3. **`app/proxy/providers.py`**: `_load_settings_config` reads the directory;
   `context_overrides` / `model_defaults` come from the `models:` block of
   the respective provider instead of from `models.cloud.overrides.yaml`.
4. **`app/engine/manager.py` + `app/local_inference/models.py`**: models
   from `providers/ai-kvm2-local.settings.yaml` (via helper; the manager keeps
   using the same reader).
5. **`app/gateway/context_metadata.py` + `app/cloud_inference/routing.py`**:
   `get_override` reads the provider file.
6. **Tests**: `tests/legacy` single-file settings_path keeps working (the
   explicit-path constructor stays); new unit test for the directory scan
   + name recognition (`*-local` → local provider).
7. **Migration**: content is known and small (6 providers, 23 local models,
   10 cloud overrides) — manual split or one migration script, then remove
   the old 4 files.

## Naming / addressing (open points)

- Provider names become `ai-kvm2-local` and `windows-gpu-local` (operator 2026-08-26).
- **Do local aliases keep working by bare name** (e.g. `llama3.2-3b` without
  a prefix)? Proposal: yes — aliases stay as now; the provider name is the
  registry name. Full addressing `ai-kvm2-local/llama3.2-3b` can be
  optional (same pattern as `{provider}/{brand}/{model}` for cloud).
- `local: true` as an explicit marker next to the name suffix (robust against
  renaming; routing uses the marker, not the string).

## Launch-settings ownership (phase B, 2026-10-25)

Since phase B the division of tasks for the managed local provider is:

- **Registry file** (`ai-kvm2-local.settings.yaml`) owns *identity*:
  canonical model names, per-model `brand:` (namespaced addressing) and the
  top-level `aliases:` surface. Since the same date bare names are no longer
  advertised (namespaced-only advertising).
- **Caretaker file** (`caretaker-llamacpp/models.local.settings.yaml`)
  owns the launch/capability settings: `path`, `context`, `ngl`, `kv_type`,
  `tensor_split`, `mmproj`, `vision_*`, `spec_*`/`draft_*`,
  `default_enable_thinking`, `extra_args`, `total_layers`,
  `grammar_decoding`, `benchmark_context_limit`, `model_type`, `engines`,
  `default_engine`.
- The registry adopts those fields at read time via the top-level pointer
  `launch_settings_file:` in the registry file; explicit values in the
  registry file win (override escape hatch). Missing/invalid
  source file = no-op. See `ModelRegistry._merge_launch_settings`.
- **New/modified launch settings belong in the caretaker file** —
  no more copies kept in the registry file.
- **Engines-shaped entries own context per engine.** An entry with `engines:`
  (and optionally `default_engine:`) carries its context window on the active
  variant when the entry has no top-level `context`/`ctx`: llama
  `context`/`vision_context`, strata `--max-context` in `strata.args` (space or
  `--max-context=VALUE`), and Basalt's router config per-alias `max-context`
  (`basalt.config` JSON, also accepting `max_context`/`context`). A bare model
  id resolves `default_engine` (then a declared `llama` variant, then the single
  declared variant); `<id>@<engine>` resolves that variant. An explicit
  top-level `context`/`ctx` still wins, and flat entries without `engines:` are
  unchanged.

## Relation to other plans

- This is the **config layer** of the provider unification
  (`docs/LAN_GPU_BACKENDS.md` + `docs/GATEWAY_MANAGER_SPLIT.md`): once
  `local` is a passive provider entry, the per-provider config fits
  onto it; the `management_url` fields relate to the manager split.
- `docs/CONFIG_SCHEMA.md` (migration table) must be updated once this is
  built: `providers.settings.yaml` / `providers.overrides.yaml` /
  `models.local.settings.yaml` / `models.cloud.overrides.yaml` → replaced
  by `providers/*.settings.yaml`.

## Order (proposal)

0. (optionally) Phase 0 of the manager split: unwind registry/selection/discovery
   — then the config split can be built independently.
1. **Config split itself**: `providers/` directory + convert readers + tests
   + migration of the 4 files. Config-only for the readers? No — code
   (paths/config_loader/providers) → gate + restart.
2. Only then the manager/Windows steps — the windows-gpu-local provider can then
   simply be added as a new provider file.

## Verification plan (if it gets built)

1. Full pytest + pre-restart gate green.
2. After restart: `/v1/models` identical to before the migration (same local
   aliases + same cloud entries + same context metadata).
3. `openrouter/…` and a local alias → 200 (same routing as before).
4. Catalog refresh keeps working; `credential_status` per provider is correct.
5. Adding a new provider = one file in `config/providers/` + hot
   reload (no restart) — the payoff of the new layout.

## `engine_urls` — engine-suffix routing (2026-12-08)

The local provider document may map **engines** to their own OpenAI-compatible
API bases. This is the additive field that lets one model id select the engine
that serves it:

```yaml
# config/providers/<local-provider>.settings.yaml
base_url: http://127.0.0.1:11440/v1     # default engine (unchanged)
engine_urls:
  llama:  http://127.0.0.1:11440/v1    # same shape as base_url
  strata: http://127.0.0.1:11460/v1
```

**Absent field = nothing changes.** No suffix ids are advertised, every request
routes exactly as before, and `/api/status` reports an empty `engine_routing`
block. The feature is opt-in per deployment.

### Model-list contract

For every local model whose caretaker catalogue entry declares an engine
variant (`engines:` block — see below) **and** whose engine appears in
`engine_urls`, `/v1/models` lists one extra entry next to the existing id:

```
<advertised-id>@<engine>          # e.g. qwen4-35b-a3b@strata
```

The advertised base id is whatever the list already shows (`{provider}/{brand}/
{model}` for branded models, the bare name otherwise), so the suffix is always
at the very end. The variant entry carries the same metadata as its base plus
`"engine": "<engine>"`. A declared variant without a configured engine URL is
not listed.

### Request contract

- The separator is `@` and only the **last** `@` can start a suffix:
  `a@b@strata` selects model `a@b` on engine `strata`.
- The tail is a suffix only when it names a **configured** engine. Otherwise the
  whole string is the model id, so `naam@vllm` keeps the existing
  `404 model_not_served` response — never a silent fallback to `base_url`.
- A configured engine that the model does not declare is also
  `404 model_not_served`; no upstream call is made.
- The suffix is stripped before the upstream hop: the engine receives the bare
  model name in the request body.
- `/v1/models/{id}` resolves a listed suffixed id as well.

### The bare name and the activation route

- A model requested by its **bare** id is served by the engine its catalogue
  entry resolves to: `default_engine` (adopted with the `engines` block), the
  entry's only variant when it declares exactly one, or a flat `kind:` entry —
  caretaker's own resolution rule, so the two sides cannot disagree about who
  serves a name.
- That resolved engine decides **both** the upstream hop and the caretaker
  activation route. A non-llama default uses its `engine_urls` base instead of
  `base_url` (the llama port cannot serve it); llama keeps `base_url`. For the
  activation, llama keeps `POST /ensure` and every other engine has its own
  `POST /<engine>/ensure` surface (caretaker #53). The route is chosen **once**
  from the resolved engine: there is deliberately no `/ensure` →
  `/<engine>/ensure` fallback chain, which would activate two engines and hide
  the real refusal.
- Only an engine present in `engine_urls` is routable — for a bare name exactly
  as for a suffix — so an installation without the field keeps today's routing.
- A caretaker rejection of the activation stays a typed error that **names the
  route** (`… rejected the request on /strata/ensure (status 409) …`) and never
  becomes a local-backend fallback: a live caretaker owns the backend, and
  Guardian must not become a second controller.

### Caretaker catalogue contract

Caretaker owns the model settings. An engine variant is declared per model in
the document referenced by `launch_settings_file:`; Guardian adopts the block
through the normal launch-field merge (`engines` and `default_engine` are
adopted fields — a value the provider document sets itself still wins):

```yaml
models:
  qwen4-35b-a3b:
    default_engine: strata         # engine a BARE id is served by
    engines:
      strata:                      # mapping form; a list of names also works
        strata:
          args: ["--max-context", "262144"]
      llama:
        context: 262144            # vision_context/text_context also accepted
      basalt:
        basalt: {config: /home/flip/basalt/basalt_config.json}
```

The context window a client sees for an engines-shaped model follows the same
variant selection (see "Launch-settings ownership" above): the top-level
`context`/`ctx` wins, otherwise the active engine variant's own value; a
non-llama variant never asks llama.cpp's `/props` for its context.

### Operational notes

- `engine_urls` is read from the provider document that owns the local model
  registry (`config/providers/<local-provider>.settings.yaml`). If that
  document has no `engine_urls` key, a single other provider declaring one is
  used; two declarations are ambiguous and disable the feature with a warning.
- Invalid entries (non-http(s) URL, engine name that is not a plain id) are
  skipped with a warning; the engine is simply not routable.
- The request-time **destination policy** is unchanged and still authoritative:
  an engine URL must be an approved destination
  (`destination_policy.allow` in `config/global.settings.yaml`, e.g. add
  `127.0.0.1:11460`), otherwise the guarded transport refuses the hop with
  `destination_denied`. `engine_urls` does not widen that allowlist.
- `POST /api/config/reload` applies a changed `engine_urls` map without a
  restart. `/api/status` reports `engine_routing.configured` (engine → API base)
  and `engine_routing.current_model_engines` (the variants the catalogue
  declares for the active model) so a measurement is traceable.
