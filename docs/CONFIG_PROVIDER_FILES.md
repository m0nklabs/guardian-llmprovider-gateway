# Per-provider configuratiebestanden — plan (2026-08-26, GEÏMPLEMENTEERD)

> Status: **geïmplementeerd** (2026-08-26, PR #3 / issue #1 fase F2).
> Doel bereikt: één configuratiebestand per provider in plaats van de huidige
> defaults/overrides-split tussen lokale en cloud-settings. Het
> local/cloud-onderscheid is dan aan de **providernaam** te zien
> (`ai-kvm2-local`, `windows-gpu-local` vs `openrouter`, `google`, …).
> Zie `docs/CONFIG_SCHEMA.md` (migratietabel) voor de eindstand.

## Huidige situatie (geverifieerd 2026-08-26)

| Bestand | Inhoud | Probleem |
|---|---|---|
| `config/providers.settings.yaml` | provider defaults: base_url, api_key, timeout, model_prefixes, enabled | gescheiden van z'n overrides |
| `config/providers.overrides.yaml` | per-provider overrides: catalog_url, catalog_allowlist (nvidia 40) | overrides leven apart van de provider |
| `config/models.local.settings.yaml` | lokale registry: 23 modellen (path, context, ngl, kv_type, tensor_split, extra_args, switch policy) | apart van de lokale provider |
| `config/models.cloud.overrides.yaml` | per-model: context_window + model_defaults (max_tokens/temperature/top_p/seed) voor cloud | apart van de cloud-providers |
| `config/global.settings.yaml` | cross-cutting: proxy, queue, capture, failover, scaler, grammar, services, benchmark | blijft (geen provider-gebonden) |
| `config/guardian.keys.yaml` | named API keys | blijft (geen provider-gebonden) |

Lezers die op deze layout draaien: `app/paths.py` (pad-helpers),
`app/config_loader.py` (deep-merge providers.settings + overrides),
`app/proxy/providers.py` (`_load_settings_config`, derive context_overrides
uit `models.cloud.overrides.yaml`), `app/engine/manager.py` +
`app/local_inference/models.py` (models.local), `app/gateway/context_metadata.py`
+ `app/cloud_inference/routing.py` (context_window / model_defaults via
`get_override`), plus `scripts/*` via `local_models_file()` /
`models_cloud_overrides_file()`.

## Doelbeeld

```
config/
├─ global.settings.yaml          # cross-cutting (ongewijzigd)
├─ guardian.keys.yaml            # keys (ongewijzigd)
└─ providers/                    # NIEUW: één bestand per provider
   ├─ ai-kvm2-local.settings.yaml    # = vroegere models.local.settings.yaml
   │                                 #   + lokale provider-blok (base_url, management_url)
   ├─ windows-gpu-local.settings.yaml     # Windows-host (later, zelfde vorm)
   ├─ openrouter.settings.yaml       # base_url + api_key + prefixes + catalog_url
   │                                 #   + per-model overrides (was models.cloud.overrides.yaml)
   ├─ nvidia.settings.yaml
   ├─ google.settings.yaml
   ├─ openai.settings.yaml
   ├─ poolside.settings.yaml
   └─ groq.settings.yaml
```

**Vorm van een provider-bestand** (alles van die provider op één plek):

```yaml
# openrouter.settings.yaml
enabled: true
base_url: https://openrouter.ai/api/v1
api_key: ${OPENROUTER_API_KEY}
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
management_url: http://127.0.0.1:11441   # manager-contract (later; zie GATEWAY_MANAGER_SPLIT.md)
local: true                               # expliciete marker (naast de naam-suffix)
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

**Overrides verdwijnen als apart bestand** — de defaults/overrides-merge
laag vervalt; één bestand is de waarheid. Secrets blijven `${VAR}` in het
bestand. Optioneel later: per provider een `*.overrides.yaml` ernaast voor
omgeving-specifieke deltas, maar niet nu.

## Wat verandert in de code (inschatting, NIET begonnen)

1. **`app/paths.py`**: `PROVIDERS_DIR = CONFIG_DIR / "providers"`,
   helpers `provider_settings_file(name)` + `provider_names()` (scan
   `*.settings.yaml`); `local_models_file()` blijft bestaan maar resolvert
   naar `providers/ai-kvm2-local.settings.yaml` (compat voor scripts/tests).
2. **`app/config_loader.py`**: deep-merge van twee bestanden → directory-scan
   (per provider één dict, geen merge-laag meer).
3. **`app/proxy/providers.py`**: `_load_settings_config` leest de directory;
   `context_overrides` / `model_defaults` komen uit het `models:`-blok van
   de betreffende provider i.p.v. uit `models.cloud.overrides.yaml`.
4. **`app/engine/manager.py` + `app/local_inference/models.py`**: models
   uit `providers/ai-kvm2-local.settings.yaml` (via helper; de manager blijft
   dezelfde lezer gebruiken).
5. **`app/gateway/context_metadata.py` + `app/cloud_inference/routing.py`**:
   `get_override` leest het provider-bestand.
6. **Tests**: `tests/legacy` single-file settings_path blijft werken (de
   explicit-path-constructor blijft); nieuwe unit-test voor de directory-scan
   + naam-herkenning (`*-local` → lokale provider).
7. **Migratie**: inhoud is bekend en klein (6 providers, 23 lokale modellen,
   10 cloud overrides) — handmatige split of één migrationscript, daarna de
   oude 4 bestanden verwijderen.

## Naamgeving / adressering (open punten)

- Providernamen worden `ai-kvm2-local` en `windows-gpu-local` (operator 2026-08-26).
- **Blijven lokale aliases bare-name werken** (bv. `llama3.2-3b` zonder
  prefix)? Voorstel: ja — aliases blijven zoals nu; de provider-naam is de
  register-naam. Volledige adressering `ai-kvm2-local/llama3.2-3b` kan
  optioneel (zelfde patroon als `{provider}/{brand}/{model}` bij cloud).
- `local: true` als expliciete marker naast de naam-suffix (robust tegen
  hernoemen; routing gebruikt de marker, niet de string).

## Launch-settings ownership (phase B, 2026-10-25)

Sinds phase B is de taakverdeling voor de managed lokale provider:

- **Registry-bestand** (`ai-kvm2-local.settings.yaml`) bezit *identiteit*:
  canonical modelnamen, per-model `brand:` (namespaced adressering) en de
  top-level `aliases:`-surface. Sinds dezelfde datum worden bare namen niet
  meer geadverteerd (namespaced-only advertising).
- **Caretaker-bestand** (`caretaker-llamacpp/models.local.settings.yaml`)
  bezit de launch/capability-settings: `path`, `context`, `ngl`, `kv_type`,
  `tensor_split`, `mmproj`, `vision_*`, `spec_*`/`draft_*`,
  `default_enable_thinking`, `extra_args`, `total_layers`,
  `grammar_decoding`, `benchmark_context_limit`, `model_type`.
- De registry adopteert die velden at-read-time via de top-level pointer
  `launch_settings_file:` in het registry-bestand; expliciete waarden in het
  registry-bestand winnen (override escape hatch). Ontbrekend/ongeldig
  bronbestand = no-op. Zie `ModelRegistry._merge_launch_settings`.
- **Nieuwe/modificeerde launch-instellingen horen in het caretaker-bestand** —
  geen copies meer in het registry-bestand bijhouden.

## Verhouding tot andere plannen

- Dit is de **config-laag** van de provider-unificatie
  (`docs/LAN_GPU_BACKENDS.md` + `docs/GATEWAY_MANAGER_SPLIT.md`): zodra
  `local` een passieve provider-entry is, past de per-provider config
  daarop; de `management_url`-velden hangen samen met de manager-split.
- `docs/CONFIG_SCHEMA.md` (migratietabel) moet worden bijgewerkt zodra dit
  gebouwd wordt: `providers.settings.yaml` / `providers.overrides.yaml` /
  `models.local.settings.yaml` / `models.cloud.overrides.yaml` → vervangen
  door `providers/*.settings.yaml`.

## Volgorde (voorstel)

0. (eventueel) Fase 0 van de manager-split: registry/keuze/discovery
   ontdraaien — dan is de config-split onafhankelijk bouwbaar.
1. **Config-split zelf**: `providers/`-directory + lezers ombouwen + tests
   + migratie van de 4 bestanden. Config-only voor de lezers? Nee — code
   (paths/config_loader/providers) → gate + restart.
2. Daarna pas de manager/Windows-stappen — de windows-gpu-local-provider kan dan
   puur als nieuw provider-bestand bijkomen.

## Verificatieplan (als het gebouwd wordt)

1. Full pytest + pre-restart gate groen.
2. Na restart: `/v1/models` identiek aan vóór de migratie (zelfde lokale
   aliases + zelfde cloud-entries + zelfde context-metadata).
3. `openrouter/…` en lokaal alias → 200 (zelfde routing als voorheen).
4. Catalog-refresh blijft werken; `credential_status` per provider klopt.
5. Nieuwe provider toevoegen = één bestand in `config/providers/` + hot-
   reload (geen restart) — de pay-off van de nieuwe layout.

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
      strata: {context: 262144}   # mapping form; a list of names also works
```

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
