# Guardian Config Schema — plan

> Status: **IMPLEMENTED** (2026-08-21, PR #9 on branch `config-schema-catalog-url`)
> Goal: strip `config/settings.yaml` down so every setting has its own clear
> file — no more "everything.yaml". Naming: domain-first, sortable,
> self-describing (operator: "file names must already be clear on the outside,
> easy to sort, directory naming done like a pro").

## 1. Naming convention

Pattern: `<domain>.<kind>.<scope?>.yaml`, with an exception for models where
the scope precedes the kind: `<domain>.<scope>.<kind>.yaml`.

- **domain** — what it is about: `global` (global infra/subsystem), `providers`
  (cloud gateways), `models` (models), `guardian` (the product itself: API keys).
- **kind** — `settings` (defaults) or `overrides` (deviations). The name says it.
- **scope** (for models) — `local` or `cloud`, placed after domain and before kind:
  `models.cloud.settings.yaml`, `models.local.overrides.yaml`.
- **entity form** (for guardian): the file does not represent "settings/overrides"
  but a concrete entity (identities/keys): `guardian.keys.yaml`.

So the two schemas:
- generic: `<domain>.<kind>.yaml` (e.g. `global.settings.yaml`, `providers.overrides.yaml`)
- models:  `<domain>.<scope>.<kind>.yaml` (e.g. `models.cloud.overrides.yaml`)
- entity:  `<domain>.<entity>.yaml`     (e.g. `guardian.keys.yaml`)

Sortable: grouped per domain (global → guardian → models → providers),
within models cloud before local. You can see at a glance what is defaults vs deviations.

```
config/
├─ .env                            # SECRETS + machine paths (${VAR} expansion)
├─ global.settings.yaml            # GLOBAL: proxy/queue/timeouts/scaler/capture/grammar/cloud_retry/failover/benchmark/services
├─ guardian.keys.yaml              # Guardian API keys (36, cloud_gateway_access)
└─ providers/                      # ONE file per provider (F2, docs/CONFIG_PROVIDER_FILES.md)
   ├─ ai-kvm2-local.settings.yaml  # local provider: base_url + models/aliases/guardian registry
   ├─ openrouter.settings.yaml     # base_url/api_key/timeout/prefixes + catalog_url + models:-overrides
   ├─ nvidia.settings.yaml         # same + catalog_allowlist + models:-overrides
   ├─ google.settings.yaml
   ├─ openai.settings.yaml         # + models:-overrides (gpt-4o etc.)
   ├─ poolside.settings.yaml
   └─ groq.settings.yaml

# F2 (2026-08-26) replaces: providers.settings.yaml + providers.overrides.yaml +
#   models.local.settings.yaml + models.cloud.overrides.yaml with the providers/
#   directory (one document per provider, incl. per-model overrides in `models:`).
# Reserved (NOT shipped yet — no runtime consumer yet):
#   models.cloud.settings.yaml  (cloud model defaults)
#   models.local.overrides.yaml (local model overrides)
```

## 2. Complete config landscape (current → new)

| Current | New | Role |
|---|---|---|
| `.env` | `.env` (unchanged) | secrets + machine |
| `guardian_apikeys.yaml` | `guardian.keys.yaml` | Guardian keys — compat symlink removed 2026-08-22 |
| `local_models.yaml` (+ symlink `models.yaml`) | `providers/ai-kvm2-local.settings.yaml` | local registry (`local_models.yaml` symlink now points to the provider file) |
| `cloud_models.yaml` | *(per-provider `models:` block, F2)* | cloud model overrides + sampling/context — compat symlink removed 2026-08-22 |
| `providers.settings.yaml` + `providers.overrides.yaml` | `providers/<name>.settings.yaml` | one file per provider (F2, 2026-08-26) |
| `models.local.settings.yaml` | `providers/ai-kvm2-local.settings.yaml` | local registry (models/aliases/guardian in the local provider file) |
| `models.cloud.overrides.yaml` | `providers/<name>.settings.yaml` → `models:` block | per-model overrides with the correct provider (F2) |
| *(new, reserved)* | `models.cloud.settings.yaml` | cloud model defaults — **no consumer yet, not delivered yet** |
| *(new, reserved)* | `models.local.overrides.yaml` | local model overrides — **no consumer yet, not delivered yet** |
| `providers.*` in settings.yaml | `providers/<name>.settings.yaml` | provider config |
| `settings.yaml` | `global.settings.yaml` | global infra + subsystem |
| `api_keys.json`, `cloud_keys.json`, `models.yaml`, `benchmark_models.json` | *(removed 2026-08-22)* | legacy — replaced by `guardian.keys.yaml` and `providers/ai-kvm2-local.settings.yaml` respectively; see `.scratch/cleanup/legacy-config/` |
| `current_model.args/.sig`, `data/cloud_catalog_cache.json` | unchanged | runtime, not hand-editable |

## 3. Mapping: where each settings.yaml key goes

| Current key | New location |
|---|---|
| `providers` | `providers/<name>.settings.yaml` — one document per provider (F2) |
| `context_overrides` | per-provider `models:` block (context_window) — was `models.cloud.overrides.yaml` |
| `proxy`, `services`, `services_to_stop`, `services_control`, `queue`, `timeouts`, `scaler`, `benchmark` | `global.settings.yaml` |
| `capture`, `grammar`, `cloud_retry`, `failover_health` | `global.settings.yaml` |
| `failover_groups` (failover.py) | `global.settings.yaml` |

## 4. Catalog endpoint and discovery as provider settings

Each provider may set `catalog_url` (default `/models`):

```yaml
# config/providers/openrouter.settings.yaml
enabled: true
base_url: https://openrouter.ai/api/v1
api_key: ${OPENROUTER_API_KEY}
timeout_seconds: 1200
model_prefixes: [...]
catalog_url: /models/user   # only genuinely reachable models (guardrails/privacy filtered)
```

`app/proxy/cloud_catalog.py`: `url = f"{provider.base_url}{provider.catalog_url or '/models'}"`.
An empty/whitespace `catalog_url` is normalised to `None` by
`app/proxy/providers.py` and therefore falls back to `/models`; it is not a
sentinel for "no catalog".

A provider that cannot enumerate its models opts out explicitly with
`catalog_discovery`:

```yaml
# config/providers/fish.audio.settings.yaml (speech-only provider)
catalog_discovery: false
```

| Key | Default | Meaning |
|---|---|---|
| `catalog_url` | `/models` | Path appended to `base_url`. Changing it invalidates the cold-start catalog cache entry. |
| `catalog_discovery` | `true` | Set `false` to disable catalog discovery for this provider: the refresh performs **no HTTP request**, the catalogue stays empty (including a previously persisted cache entry, which is not restored), and no failure warning repeats every refresh interval. Quoted booleans are accepted; an invalid value warns once per provider and value (a hot reload repeating the same invalid value stays quiet, a changed invalid value warns again) and keeps discovery enabled. |

The opt-out is explicit rather than inferred from `speech_adapter`: a provider
without a model-list endpoint should not depend on a speech-specific field to
stop being polled. Default behaviour for providers that omit the key is
unchanged.

### 4b. Reference catalog sources (OpenRouter-parity metadata)

A provider file may additionally declare cross-provider **reference** sources.
These are metadata-only: they are fetched independently of `catalog_url` and
never change which models are advertised, routed or allowlisted.

```yaml
# config/providers/openrouter.settings.yaml
reference_catalog:
  sources:
    - name: openrouter
      url: https://openrouter.ai/api/v1/models
      enabled: true
      ttl_seconds: 86400
      send_api_key: false
```

| Key | Default | Meaning |
|---|---|---|
| `name` | provider name | Source label reported in `metadata_sources` as `reference:<name>` |
| `url` | — | Reference catalog endpoint (required for the source to be used) |
| `enabled` | `true` | Set `false` to keep the block but stop fetching |
| `ttl_seconds` | `86400` | Refresh TTL; a fresh catalog costs zero network traffic |
| `send_api_key` | `false` | Send the declaring provider's API key with the request |

Reader: `app/proxy/openrouter_reference.py` (`ModelReferenceCatalog`). Sources
are re-read by `POST /api/config/reload`; the cache lives at
`data/model_reference_catalog.json` (`app/paths.py:model_reference_catalog_file`).
Full field contract: `@docs/OPENROUTER_PARITY.md` §2.

### 4c. OpenRouter lowest-cost service-tier policy

Provider files accept `service_tier_policy: disabled` (default) or
`service_tier_policy: lowest_cost` (OpenRouter only). Unknown values or enabling
it for another provider reject configuration loading with `ValueError`; the
cost policy is never silently removed. Failed parsing preserves the previously
loaded provider/model/prefix/context registry rather than publishing partial
configuration. This is a provider field, **not** a
`models:` override or a globally flattened model default. The tracked OpenRouter
file enables it; production activation is a separate operator action.

`lowest_cost` requests the **cheapest eligible price-sorted upstream endpoints
under account/request restrictions**, using OpenRouter's `:floor` variant on
the resolved upstream model. Standard and Flex compete by price; explicitly
pinning `service_tier: flex` is not equivalent. OpenRouter performs its existing
endpoint fallback at each endpoint's price. Guardian adds no inference retry,
changes no retry configuration, and does not guarantee an absolute monetary
minimum or maximum bill across token mixes, models or providers.

- Supported ingress: Chat Completions, native OpenRouter Messages, and the
  existing Responses-to-Chat bridge. Other endpoints reject enabled policy
  with HTTP 400. Disabled policy retains existing endpoint/provider behavior.
- Plain model IDs get `:floor`; existing `:floor` is idempotent. Separate
  `:free` catalog models stay exactly `:free` (all their endpoints are free),
  with no paid-model fallback. Other/combined variants, presets and OpenRouter
  router pseudo-models reject with HTTP 400, rather than lose capabilities or
  silently select another model. Successful native JSON/SSE responses retain
  the client's model identity; the wire-only suffix does not leak into it.
- Explicit caller **or model-default** `service_tier` (including `default`,
  `flex`, null), `speed`, `models`, `fallbacks`, `route`, `router`, `routing`,
  `order`, `sort`, `preset`, or `plugins` conflicts and returns HTTP 400 before
  that candidate's upstream send. Validation precedes protocol translation too. The policy
  deliberately rejects even explicit price sorting to keep one routing owner.
- `provider` must be an object. Allowed keys are `only`, `ignore`,
  `data_collection`, `zdr`, `max_price`, `require_parameters`, `quantizations`,
  and `enforce_distillable_text`. They remain unchanged as eligibility/privacy/
  price constraints, including across Responses translation. Allow/denylists
  must be string lists. `only` accepts base-provider names only: slash-qualified
  endpoint selectors reject, because they can admit premium tiers independently
  of Floor. Endpoint-specific `ignore` denylists survive. Other keys fail closed,
  including ordering, sorting (also object forms), fallback disabling and
  preferred throughput/latency thresholds that can deprioritize cheap endpoints.
- Existing provider-level `service_tier` defaults (such as the old `flex`)
  are deliberately not injected when this policy is enabled. Remove that old
  default when migrating; disabling policy restores its legacy precedence.
  Caller/model tier intent is rejected, not silently rewritten. Direct native
  Anthropic tier names are not reinterpreted as an OpenAI enum.

**Account-side limitation:** workspace/preset defaults can fill in an absent
`service_tier` and override Floor tier admission; workspace tier restrictions
can exclude Flex. Configure the OpenRouter workspace without a pinned default
and allow desired tiers. Guardian does not inspect or change those settings.
API response tier metadata remains upstream/bridge behavior; the pre-existing
Responses tier-echo and ambiguous transport-retry limitations are out of scope.
No new paid probe is needed to validate this policy's local contract.

Sources: [OpenRouter service tiers](https://openrouter.ai/docs/guides/features/service-tiers.md),
[provider routing](https://openrouter.ai/docs/guides/routing/provider-selection.md),
[free variant](https://openrouter.ai/docs/guides/routing/model-variants/free.md).

## 5. Who reads the current settings.yaml (consumer impact)

| Key | Reader |
|---|---|
| `providers` | `proxy/providers.py`, `proxy/ratelimit.py` |
| `proxy` | `config_loader.py`, `proxy/server.py` |
| `queue` | `main.py`, `config_loader.py`, `tweaker/legacy/benchmark_suite_v1.py` |
| `timeouts` | `config_loader.py`, `local_inference/models.py` |
| `scaler` | `proxy/scaler.py` |
| `capture` | `capture/config.py` |
| `grammar` | `gateway/normalization.py`, `config_loader.py`, `local_inference/ollama.py` |
| `cloud_retry` | `gateway/admin_api.py`, `config_loader.py`, `proxy/server.py` |
| `failover_health` | `gateway/admin_api.py`, `config_loader.py`, `proxy/server.py` |
| `context_overrides` | `proxy/providers.py` |
| `services` | `engine/manager.py` |
| `benchmark` | `scheduler/manager.py` |
| `services_to_stop`, `services_control` | `scheduler/manager.py` |
| `failover_groups` | `proxy/failover.py` |

`app/config_loader.py` = central read switch: merges the new files into the
existing config dict, so all `.get("key")` reads remain intact.

## 6. Migration steps (operator: direct full cutoff)

1. **Backup**: `cp config/settings.yaml config/settings.yaml.bak` (rollback).
2. **Create new files** according to §1, with content redistributed from §3.
   Overrides and cloud defaults start as empty templates.
3. **Compat symlinks** (short-lived) so hardcoded `paths.py` references keep
   working: `models.yaml`, `local_models.yaml`, `cloud_models.yaml`,
   `settings.yaml`, `guardian_apikeys.yaml` → symlink to the new names.
   (**Final state 2026-08-22:** only `local_models.yaml` still exists as a
   compat symlink; `models.yaml`, `settings.yaml`, `cloud_models.yaml` and
   `guardian_apikeys.yaml` have been removed — the code points to the
   canonical names through the `app/paths.py` resolvers.)
4. **`config_loader.py`**: read + merge `global.settings.yaml` →
   `providers.settings.yaml` → `providers.overrides.yaml` (overrides win)
   into the same config dict. All consumers keep working.
5. **`providers.py`**: reads `providers.settings.yaml` + `providers.overrides.yaml`;
   `CloudProvider` gains `catalog_url`.
6. **`cloud_catalog.py`**: `catalog_url or "/models"`.
7. **Convert direct file readers/writers** (copilot review pt3 — these bypass
   `config_loader.py` and open `config/settings.yaml` directly; they break if
   the compat symlink goes away, and scaler/guardianctl can write to the wrong
   layer):
   - `app/proxy/scaler.py` (lines 73/161/181) — reads and writes `:73` + profiles
   - `app/capture/config.py` (`:254`) — reads the capture block
   - `app/scheduler/manager.py` (`:25`) — reads services/services_to_stop/benchmark
   - `app/proxy/failover.py` (`:283`) — reads failover_groups
   - `scripts/guardianctl.py` (`:34`) — reads/writes the capture CLI
   Every reader must point to the correct new file (global vs providers), every
   writer to the correct overrides layer. This is an explicit, tested step — not
   something to argue away behind the compat symlink.
8. **`paths.py`**: update to the new file names; after a successful live switch,
   shorten the symlinks to the real names and remove `settings.yaml.bak`.
9. **`pre_restart_check.py`** (4 gates) before restart; then restart.
10. Recovery on failure: restore `cp settings.yaml.bak config/settings.yaml` +
    restore the legacy paths (no self-heal — see AGENTS.md).

## 7. Tests

- `test_config_reload.py`: reads + merges the new files (global, providers
  settings+overrides), overrides win.
- `test_providers.py`: `CloudProvider.catalog_url` default `/models`, override
  respected.
- `test_cloud_catalog.py`: `refresh_provider` uses `catalog_url` when set.
- Existing suite 100% green (merged dict keeps top-level keys compatible).

## 8. Risks & mitigation

- **Crash on restart due to a missed reference** → direct cutoff (operator's
  choice). Mitigation: backup (§6.1), compat symlinks (§6.3), merged dict (§6.4),
  gate (§6.8), recovery (§6.9).
- **`/models/user` filter** → first `providers.overrides.yaml` entry: `catalog_url`.
- **`model_defaults` from cloud_keys.json** (temp/top_p/max_tokens/seed) →
  `models.cloud.overrides.yaml` before removal of cloud_keys.json.

## 9. `auth` — privilege scopes (G1-01, 2026-10-28)

Source of record: `docs/decisions/G1-01-privilege-scopes.md`. Added to
`config/global.settings.yaml`; hot-reloadable through `POST /api/config/reload`
(no restart needed to move the window).

```yaml
auth:
  scopes_enforced_after: "2026-11-11T00:00:00Z"
```

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `auth.scopes_enforced_after` | ISO-8601 UTC timestamp (string) | `"2026-11-11T00:00:00Z"` | Instant from which a key **without** `metadata.scopes` is a plain `client` key. Before it, such a key keeps the pre-G1-01 flat access to privileged routes, with a structured grace log and `guardian_scope_grace_calls_total` on every privileged call. |

Rules:

- Keys carry their scopes in the key store, not here:
  `config/guardian.keys.yaml` -> `<token>.metadata.scopes: [client, operator]`.
  `admin` implies `operator`, `client` and `capture-export`; `operator` implies
  `client`; `capture-export` implies nothing else.
- Least-privilege end state (2026-12-09): the dashboard's read-only GETs
  (`/api/stats`, `/api/keys`, `/api/cloud/catalog`, `/api/benchmark`) need
  `operator`; the mutating routes it drives (`POST /api/keys`,
  `POST /api/cloud/catalog/refresh`, `POST /api/config/reload`, the benchmark
  controls) stay `admin`. The enforced route -> scope table is
  `docs/decisions/G1-01-privilege-scopes.md` §3, pinned in code by
  `app/proxy/scopes.py:ROUTE_SCOPES`.
- **Absent/unparseable value enforces immediately** (fail-closed): a missing
  section, a typo'd timestamp or a non-ISO value never re-opens the permissive
  window. The same applies to an absent `auth` section.
- An unquoted YAML timestamp (`scopes_enforced_after: 2026-11-11T00:00:00Z`) is
  parsed by PyYAML into a `datetime`; both shapes are accepted. A naive value is
  interpreted as UTC.
- Moving the timestamp is itself an `admin` operation (it widens or narrows every
  legacy key's privilege), so it is not part of the `client`-reachable surface.
- Shipped default rationale: two weeks after the decision record, so the
  operator can scope the existing named keys (dashboard read-only `[operator]`,
  dashboard controls and key minting `[admin]`, monitoring, lifecycle scripts,
  export tooling) without an unattended break. Change the date in place when the
  migration is scheduled; the value is documented in the file's own comments as
  well.

## 10. `admission` — bounded ingress (G1-03, 2026-10-28)

Source of record: `docs/decisions/G1-03-admission-and-audit.md`. Added to
`config/global.settings.yaml`. `max_body_bytes`, `rate_limit.*` and
`queue_full_retry_after_seconds` are re-read per request and therefore
hot-reloadable through `POST /api/config/reload`; `queue_max_depth` is read when
the queue object is built and needs a restart (like the rest of `queue`).

```yaml
admission:
  max_body_bytes: 33554432                 # 32 MiB
  queue_max_depth: 32
  queue_full_retry_after_seconds: 60
  rate_limit:
    requests_per_minute: 300
    burst: 300
```

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `admission.max_body_bytes` | positive integer (bytes) | `33554432` (32 MiB) | Request body ceiling. Over it: `413 request_too_large` — a declared `Content-Length` is refused without reading, an unlabelled body is stopped at the byte. |
| `admission.queue_max_depth` | positive integer | `32` | Maximum number of requests *waiting* for a slot (`max_concurrent` still bounds execution). Over it: `503 queue_full`, refused before the entry is registered. **Restart-only.** |
| `admission.queue_full_retry_after_seconds` | positive integer (seconds) | `60` | `Retry-After` sent with that `503`. One local generation is tens of seconds, so a minute is the useful retry scale. |
| `admission.rate_limit.requests_per_minute` | positive integer | `300` | Sustained per-key budget of the token bucket (one token per request). Over it: `429 rate_limited` with `Retry-After`. |
| `admission.rate_limit.burst` | positive integer | `300` | Tokens available at rest, i.e. how much of a minute's allowance can be spent at once (reconnect storms, parallel tool calls). |

Rules:

- **Keyed on identity, not IP.** The bucket belongs to the authenticated key's
  G1-01 fingerprint (`sha256(token)[:12]`). Two keys behind one NAT get two
  buckets; one key shares its bucket across every route it calls.
- **Single process.** Buckets live in memory and reset with the service; two
  Guardian replicas would each enforce its own budget (multi-replica accounting
  is out of scope for G1-03).
- **Absent ≠ malformed** (same rule as §9 and G1-02): a missing section or key
  falls back to the shipped default with a WARNING, so a config file that
  predates this record does not take admission down on the next restart. A
  **malformed** value (wrong type, `null`, boolean, float, numeric string, `0`,
  negative, non-mapping `rate_limit`) refuses the requests that bound guards
  with `503 admission_misconfigured` naming the `limit` and the `reason`; the
  other bounds keep working.
- **No "off" value.** Unlike `queue.queue_timeout_seconds` (`0` = unbounded,
  kept as #45 shipped it), `0`/`-1` are malformed here: a bound that one digit
  can switch off is a bound nobody can rely on. Raise the number instead.
- A malformed `queue_full_retry_after_seconds` refuses the **queue-depth** bound
  (a broken hint never silently becomes "no hint").
- Shipped default rationale — **safe but not tuned**: 32 MiB admits large
  multimodal prompts and speech uploads with orders of magnitude of headroom;
  depth 32 is 32× the highest depth ever measured (1, with `max_concurrent: 1`);
  300 requests/minute is an order of magnitude above the heaviest measured
  minute (~9-20 requests) with a full minute spendable at once. These protect the
  process from unbounded bodies, unbounded waiting and unbounded arrival; they
  are not a capacity plan.

Related: `destination_policy` (G1-02) is documented in §11.

## 11. `destination_policy` — outbound allowlist and credential isolation (G1-02, 2026-10-28)

Source of record: `docs/decisions/G1-02-destination-and-credentials.md`;
implementation: `app/destination_policy.py`. A **config-file section** in
`config/global.settings.yaml`, not a per-provider file key. The policy is
rebuilt from the live configuration on every check (`current_policy()`), so a
change is live for the next outbound request after
`POST /api/config/reload` (admin scope, §9) — including clients that were
constructed once for the whole process; `log_startup_summary()` logs the
effective policy and any still-cleartext credential hop at startup and after
each reload.

```yaml
destination_policy:
  schemes: [http, https]
  allow:
    - host: 127.0.0.1
      ports: [4000, 4141, 8188, 11440, 11441, 11450]
      note: local llama-server, caretaker, TTS, Copilot bridge, ComfyUI
    - host: localhost
      ports: [11440]
      addresses: [127.0.0.1, "::1"]
      note: proxy.target (local llama-server via the localhost name)
    - host: 192.168.1.245
      ports: [11440, 11441, 11450, 11451]
      cleartext_credentials: true
      note: 14700k-local inference/caretaker/TTS/STT — cleartext Bearer (B-03/B-04)
    - {host: openrouter.ai, ports: [443]}
    - {host: integrate.api.nvidia.com, ports: [443]}
    - {host: api.groq.com, ports: [443]}
    - {host: api.openai.com, ports: [443]}
    - {host: generativelanguage.googleapis.com, ports: [443]}
    - {host: inference.poolside.ai, ports: [443]}
    - {host: api.fish.audio, ports: [443]}
```

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `destination_policy.schemes` | non-empty list (a bare string is accepted) of `http` / `https` | `[http, https]` | Schemes the guard accepts. Any other scheme is refused with `scheme_not_allowed`; an unsupported value *inside* this list closes the whole policy (`policy_unavailable`). |
| `destination_policy.allow` | non-empty list of entry mappings | the shipped allowlist (`SHIPPED_ALLOW`) — only when the section itself is absent | The complete approval set. There are no wildcards and no host-class shortcuts, so every reachable destination is spelled out here. |
| `allow[].host` | string: bare hostname or IP literal (no scheme, port or path) | required | The only host this entry approves, compared lowercased without a trailing dot. A host declared twice keeps its **first** entry: a later duplicate cannot widen the approved port set. |
| `allow[].ports` | integer or non-empty list of integers `1`-`65535` | required | The only ports reachable on that host. A URL without a port is checked at its scheme default (`80`/`443`). |
| `allow[].addresses` | list of IP literals (a bare string is accepted) | `[]` | Pinned resolve set. When set, every address the name resolves to must stay inside it. When empty, a *name* entry may only resolve to public addresses. A value that is not an IP literal drops the entry. |
| `allow[].cleartext_credentials` | boolean | `false` | Marks a hop that carries a Bearer key over plain `http` on the LAN (B-03/B-04). It documents and surfaces the hop; it weakens no check. |
| `allow[].note` | string | `""` | Free-text operator label; no enforcement effect. |

Rules:

- **One enforcement point, below the call sites.** Provider, catalog,
  management, speech and bridge traffic is built with `guarded_async_client(...)`,
  whose transport (`DestinationGuardTransport`) validates each request before a
  socket is opened; because the check sits in the transport, redirects, retries
  and future dynamic URLs pass the same code.
- **Only listed `(host, port)` pairs are reachable.** A URL is approved only
  when its scheme is listed, it carries no userinfo (`user:pass@` fails with
  `userinfo_not_allowed`), and its `(host, port)` matches an entry above.
- **Cloud-metadata addresses are never approvable.** `169.254.169.254`,
  `169.254.169.253`, `169.254.170.2`, `100.100.100.200` and `fd00:ec2::254`
  are refused with `metadata_host_blocked` — as a URL literal and as a resolved
  answer. An allowlist entry for one gains nothing.
- **Loopback, link-local and RFC1918 are not implicitly trusted.** They are
  usable only through an explicit entry; without one the refusal names the
  class (`loopback_not_approved`, `link_local_not_approved`,
  `private_network_not_approved`), so a misconfigured catalog URL cannot reach
  an internal admin port and an unlisted port on an approved host still fails
  with `port_not_allowed`.
- **A name entry must pin `addresses` or resolve to public addresses only.** The
  resolver is asked again at request time, every returned address is validated,
  and the connection is pinned to the validated address with `Host` and TLS SNI
  kept at the approved hostname. An answer outside a pin, or a public name
  answering with an internal address, fails with `dns_address_not_allowed`; a
  failed or empty resolution fails with `dns_resolution_failed` (never a
  fallback to connecting by name). An IP-literal entry is its own approval.
- **Redirects are never followed.** `follow_redirects=True` is refused at
  client construction (`ValueError`), the transport refuses a hop whose origin
  differs from the previous destination (`redirect_not_allowed`), and a `3xx`
  is returned to the caller untouched. A credential therefore cannot be carried
  to a new destination.
- **A credential header is bound to its own provider's destination.** A request
  carrying `authorization`, `proxy-authorization`, `x-api-key`, `api-key` or
  `x-goog-api-key` is refused unless the client was built for an owning
  provider (`credential_owner`) *and* the destination is one of that provider's
  own configured URLs (`base_url`, `management_url`, `tts_url`, `stt_url`, an
  absolute `catalog_url`) — otherwise `credential_foreign_destination`. A
  credentialed request without a declared owner fails closed
  (`credential_without_owner`). Provider A's key can never reach provider B.
  `realtime_url` is one of those own URLs; the WebSocket relay also checks it
  at handshake time with the DNS-aware destination policy.
- **TLS verification is mandatory.** The guard never sets `verify`, so httpx's
  default certificate and hostname verification stays in force, and SNI is the
  approved hostname even when the connection is pinned to an address. There is
  no skip-verification knob. `trust_env` defaults to `False`, so a proxy
  environment variable cannot route traffic around the guard.
- **Configuration load rejects, request time refuses.** Each enabled provider's
  URL fields are checked structurally at load (no DNS); an unapproved field
  flags the provider (`destination_error`, `destination_status` in
  `GET /api/cloud/providers`) with one error log line, and every request that
  would reach it still fails with the typed `502 destination_denied`.

Fail-closed rules:

- **Absent is not malformed.** A configuration without a `destination_policy`
  section falls back to the shipped allowlist (`SHIPPED_ALLOW` in
  `app/destination_policy.py`: the same hosts, ports and pins as the block
  above, without the informational `note` labels) and logs a WARNING, so a
  config file written before G1-02 does not turn the gateway into a closed
  relay on the next restart.
- **A broken policy denies everything.** A non-mapping section, a `schemes`
  value that is not a non-empty list of `http`/`https`, a missing or empty
  `allow`, or an `allow` in which no entry survives parsing yields a closed
  policy: every outbound request fails with `destination_denied` / reason
  `policy_unavailable`, and startup logs one error line naming the cause. A
  broken policy never degrades into "no policy".
- **A malformed entry is dropped loudly and only refuses its own host.** A
  missing `host`, a `ports` value that is not a non-empty integer list, an
  out-of-range port or a non-IP `addresses` value rejects that entry with one
  error log line; its host stays unreachable (a name as `host_not_allowed`, an
  address literal with its class reason) while every other entry keeps
  enforcing. A single typo neither approves what it cannot parse nor takes the
  rest of the deployment down.

Reason codes (`REASON_*` in `app/destination_policy.py`; the `reason` field of
the typed error is part of the contract, so values are added, never renamed):

| Reason | Meaning |
| --- | --- |
| `policy_unavailable` | No usable policy: the section is not a mapping, or `allow` is missing, empty or has no valid entry. Everything is refused. |
| `scheme_not_allowed` | The URL scheme is not in `destination_policy.schemes`. |
| `userinfo_not_allowed` | The URL carries `user:pass@` (allowlist-confusion trick). |
| `host_not_allowed` | The host is not an explicit entry (also used for an unparseable URL or a URL without a host). |
| `port_not_allowed` | The host is approved, the port is not (also used for an unparseable port). |
| `loopback_not_approved` | A loopback address without an entry of its own. |
| `link_local_not_approved` | A link-local address without an entry of its own. |
| `private_network_not_approved` | An RFC1918 or reserved address without an entry of its own. |
| `metadata_host_blocked` | A cloud-metadata address, as a literal or as a resolved answer. Never approvable. |
| `dns_resolution_failed` | The name did not resolve, or resolved to no address. No fallback to connecting by name. |
| `dns_address_not_allowed` | An answer outside the pinned `addresses` set, or a public name answering with a non-public address. |
| `credential_foreign_destination` | A credentialed request to a destination that is not its owning provider's own. |
| `credential_without_owner` | A credentialed request whose client declares no owner. |
| `redirect_not_allowed` | A hop to a different origin was attempted. |

## 12. `audit` — metadata-only decision audit (G1-03 part 2, 2026-10-28)

Source of record: `docs/decisions/G1-03-admission-and-audit.md` §11.
Implementation: `app/proxy/audit.py`. Added to `config/global.settings.yaml`; all
three keys are re-read from the shared configuration per decision, so
`POST /api/config/reload` applies them without a restart.

```yaml
audit:
  log_decisions: true
  buffer_size: 256
  include_key_name: true
```

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `audit.log_decisions` | boolean | `true` | Emit one structured JSON line per decision (allow `INFO`, deny `WARNING`) on logger `Guardian.Audit` with `"event":"audit"` — the sink that ships to the operator's log aggregator. `false` keeps the in-process buffer and the metric, and stops the lines. |
| `audit.buffer_size` | positive integer | `256` | Records kept in the in-process ring buffer (`audit.recent()`), **hard ceiling 1024** — a larger value is clamped, because the bound is the memory guarantee. 1024 records × ≤ 1 KiB = ≤ 1 MiB worst case. |
| `audit.include_key_name` | boolean | `true` | Include the operator-assigned key name next to the 12-hex fingerprint. Set `false` where key names are personal data (a person, a mailbox): the record then carries the fingerprint only. |

Rules — note that this section is **fail-safe, not fail-closed** (the one G1 row
that is, §11.2 of the record): a broken audit block must never refuse traffic.
Each key falls back toward its safe side, logs one `ERROR`/`WARNING`, and the
decision is still counted in `guardian_audit_records_total{decision,reason}`.

| Condition | Behaviour |
| --- | --- |
| section absent | shipped defaults, one `WARNING` |
| `buffer_size` not a positive integer | default `256`, one `ERROR` |
| `buffer_size` above `1024` | clamped to `1024`, one `ERROR` |
| `log_decisions` not a boolean | stays `true`, one `ERROR` |
| `include_key_name` not a boolean | **`false`** (omit names), one `ERROR` — a typo must never add a name |
| section present but not a mapping | shipped settings with key names omitted, one `ERROR` |

What a record contains, and what it can never contain, is stated in
`docs/API_REFERENCE.md` ("Audit records") and in the decision record §11.1. There
is no key to disable the audit itself: `log_decisions: false` only removes the
log line, and the bounded buffer plus the metric keep the decision observable.

## 13. `services_control` — idle-window host service authority (2026-12-01, #147)

The scheduler can stop and start **host** systemd units inside the idle window.
That authority is opt-in; the repository config is what smoke tests, staging
instances and throwaway roots copy, so a boot must never inherit it.

| Key | Type | Default | Meaning |
| --- | --- | --- | --- |
| `services_to_stop` | list of unit names | `[]` | Units the scheduler stops when the window opens and starts again when it closes. **Empty in the repository on purpose**: host service names are host-local configuration, and a deployment that wants this names its own units in its own copy. |
| `services_control.enabled` | boolean | `false` | The authority switch. With it absent or `false` the scheduler runs **no** systemd command at all — not for stop, not for start — and logs one informational line per window transition naming the services it refused. |

Rules:

| Condition | Behaviour |
| --- | --- |
| section and flag absent | authority off (no `systemd` action anywhere) |
| `enabled: false` | authority off, one refusal line per transition when the list is not empty |
| `enabled: true`, empty list | quiet: nothing to do, nothing to explain |
| `enabled: true`, unit file found | the existing `sudo systemctl <stop\|start> <unit>` behaviour, unchanged |
| `enabled: true`, `not-found` or `masked` unit | skipped with a `WARNING` naming the unit and the reason — no privileged call |
| `enabled: true`, template instance (`worker@blue` with only `worker@.service` on disk) | resolved through the template and acted on, like any real unit |
| `enabled: true`, symlink that cannot be resolved (loop, unreadable target) | skipped with a `WARNING`; the unit cannot load either, so no privileged call |
| `enabled` not a boolean (`"maybe"`, `1`, a list, empty) | **startup fails** with a `ValueError`; a malformed safety switch is never read as `false` |
| `services_control` not a mapping | **startup fails** with a `ValueError` |

The existence check is a read-only scan of systemd's unit load path
(`systemd.unit(5)`), so it needs no privilege and runs no command. A template
instance is resolved through its `name@.suffix` template, exactly as systemd
does; an unresolvable symlink is reported as a skip instead of ever escaping as
an exception into the scheduler loop (a symlink loop raises `RuntimeError` up to
Python 3.12 and `OSError` since). Two limits
are accepted and both degrade to a skip, never to a privileged call: a
`UnitPath=` override in `/etc/systemd/system.conf` is not modelled, and a
transient unit (`systemd-run --unit=…`) exists only in the manager's memory and
therefore reads as `not-found`. The window evaluation takes an injectable clock
(`SchedulerManager.is_idle_window(now=...)`), so no test depends on the real
weekday; the window itself is host-local wall-clock time (this host is UTC, which
is why the measured window is 04:00–11:00 UTC).

Measured 2026-12-01: `caramba-backend` and `agent-forge` — the two names this
file carried until then — have no unit file anywhere in that search path, so
every weekday between 04:00 and 11:00 UTC Guardian was issuing two failing
`sudo systemctl stop` calls and swallowing the error.

## 14. `shutdown` — graceful shutdown / drain bounds (2026-12-01)

Layer 1 of the graceful-restart plan (`docs/decisions/graceful-drain-layer-1.md`).
Code: `app/proxy/drain.py` (policy + tracker), `app/proxy/queue.py`
(`begin_drain` / `cancel_active`), `app/gateway/queue_helpers.py` (the typed
`503 shutting_down`), `app/main.py` (the shutdown watcher).

| Key | Type | Default | Bounds | Meaning |
| --- | --- | --- | --- | --- |
| `shutdown.drain_timeout_seconds` | number (seconds) | `25` | `1`..`60`, clamped | How long an **already-admitted** request may keep running after a stop was requested. New requests are refused and queued requests are shed immediately; this window is only for work that is already on a backend. |
| `shutdown.retry_after_seconds` | number (seconds) | `5` | `1`..`300`, clamped | The `Retry-After` handed to a request refused or terminated by the drain. |

Why these numbers:

* **25 s** covers a normal local generation with margin — the peak local sample
  in [G0_BASELINE.md](G0_BASELINE.md) is ~7 s — while keeping the whole stop far
  below systemd's 90 s default `TimeoutStopSec`: 25 s window + 2 s termination
  grace + the capture WAL writer's own 10 s stop budget. A cloud stream longer
  than the window is cut and logged; that is the deliberate trade-off.
* **5 s** is the ready-again latency: measured SIGTERM→exit on an idle instance
  is 0.42–0.52 s and the measured cold start is 1.50–2.15 s (six boots,
  2026-12-01), i.e. under 2.7 s worst case. The client is pointed at a listener
  that is already serving, not one still binding.
* The **60 s ceiling** exists because a drain that outlives `TimeoutStopSec`
  turns a graceful stop into SIGKILL — which loses the very WAL tail this
  feature protects.

Rules:

| Condition | Behaviour |
| --- | --- |
| section or key absent | the shipped default, logged once at `ERROR` at startup (the safe direction here is *bounded*, unlike an admission bound) |
| value not a number / boolean / non-finite / not representable as a float (an overflowing integer) | shipped default + `ERROR` naming the key and the value |
| value outside the documented bounds | clamped to the nearest bound + `WARNING` |
| `shutdown` not a mapping | every key falls back to its default + one `ERROR` |
| `0` / negative / `null` | **not** an "off" switch: clamped to `1` s (a stopped process has no unbounded wait to offer) |

**Restart-only.** The coordinator resolves this section once, when the process
starts; `POST /api/config/reload` does not apply it (the same rule as the
`queue` section, and for the same reason: the coordinator is wired into the
listeners at import time).

Behaviour in one line per stage — see the decision record for the full sequence:
new requests get `503 shutting_down`, *waiting* requests are shed with the same
503 (they produced nothing), running requests get `drain_timeout_seconds` to
finish, and whatever is still running then is terminated and logged per request
(a stream cut mid-flight is logged distinctly from a finished one). Capture's
WAL writer stops **after** the drain window closes, so the last record is still
written.

## 15. `caretaker` — control timeout vs. activation deadline (guardian#192)

The daemon-handoff section. Code: `app/config_loader.py`
(`_CARETAKER_DEFAULTS` / `_CARETAKER_BOUNDS`, `load_caretaker_runtime_config`),
`app/gateway/caretaker_client.py` (the transport budgets),
`app/gateway/caretaker_runtime.py` (the deadline around one activation).

| Key | Type | Default | Bounds | Meaning |
| --- | --- | --- | --- | --- |
| `caretaker.client_timeout_seconds` | number (seconds) | `5.0` | `0.5`..`30`, clamped | Per-request budget for the calls that **answer**: `/status`, `/unload`, `/<engine>/release`. |
| `caretaker.activation_deadline_seconds` | number (seconds) | `180.0` | `1`..`900`, clamped | How long ONE activation — a cold engine start — may be waited for. |
| `caretaker.adopt_poll_seconds` | number (seconds) | `120` | `1`..`600`, clamped | Bounded adoption window after the activation probe fails (llama only). |
| `caretaker.rebind_poll_attempts` | integer | `15` | `0`..`60`, capped by the 120 s budget | Re-bind poll iterations after a hard connection refusal. |
| `caretaker.rebind_poll_interval_seconds` | number (seconds) | `1.0` | `0.1`..`30`, clamped | Sleep between those iterations. |

**Why two budgets.** They measure two different things. A control call is a
question the daemon answers in milliseconds; an *activation* is caretaker
holding `POST /ensure` (or `POST /<engine>/ensure`) open until the engine
reports ready, so **the cold-start duration is the response time**. Measuring
that call against the control timeout was a category error: the deployed
`0294334` bounded a 50-64 s operation with 5 s, reported a transport timeout as
`503`, and left the client to retry until some attempt found the engine already
warm. Survivors of that were the retries, not the design.

**Why 180 s.** Measured cold starts on this host (2026-12-09): 50 s for the
Strata *loop* profile, ~64 s for the *MTP* profile. 60 s would be the measured
**maximum**, not a bound. 180 s is 2.8× that maximum, and it is deliberately
above caretaker's own readiness budget (`CARETAKER_STRATA_WAKE_TIMEOUT`,
default 120 s): an activation Guardian abandons before the daemon does loses
the daemon's own typed diagnosis (`strata_wake_timeout`) on the way out. The
remaining 60 s covers what happens around the readiness wait — caretaker
serialises ensure and release on one lifecycle lock, so an in-flight release
(adapter stop budget 35 s + 5 s SIGKILL reap) may run first: 120 + 40 = 160 s,
inside 180 s. Raise it for slower hardware; do not use it to restore fail-fast.

Rules:

| Condition | Behaviour |
| --- | --- |
| section or key absent | shipped default (this is the normal path: the setting is only needed to *change* the budget) |
| value not a number | shipped default |
| value outside the bounds | clamped to the nearest bound |
| `0` / negative | not an "off" switch: clamped to the 1 s floor |

**Hot-reload.** Both budgets are read per call through
`load_caretaker_runtime_config()`, so `POST /api/config/reload` retunes them
without a restart (the poll windows above behave the same way).

**What the client sees.** The activation is *held*, not retried in a
client-visible loop: with the budget in place the first request after an
idle-stop returns a completion. If the deadline does pass, the error is typed
(`ModelActivationTimeout`, a `ModelLoadError` subclass) and its message names
the engine, the model, the route, the deadline and the **measured** elapsed
seconds; the hotpath's existing mapping turns that into the 503 body, so the
client gets the diagnosis instead of a bare status. Caretaker's own wake timeout
(`strata_wake_timeout` / `model_wake_timeout`) is a **start timeout**, not a
failed load: Guardian retries the ensure once inside the remaining deadline and
otherwise raises `ModelStartTimeout` (also a `ModelLoadError` subclass) whose
message says the start timed out. Caretaker stops its unready start before
answering a wake timeout, so the retry is a fresh activation; the single retry
also covers a wake timeout from the swap path's post-release cold ensure (as a
plain ensure, never a second release/swap; a conflict on that plain retry is
an ensure-stage `EngineSwapError`). A retry refused with caretaker's
`409 lifecycle_busy` concurrency refusal reports the original start timeout;
every other status propagates truthfully instead of being masked as a timeout.
The single retry only uses what remains of
`caretaker.activation_deadline_seconds` after caretaker's wake timeout: deployed
here (180 s deadline, `CARETAKER_STRATA_WAKE_TIMEOUT=170`) that leaves ~10 s, and
with caretaker's 120 s default it leaves ~60 s. No retry runs when the deadline
is already spent; a retry that itself outlives the deadline still fails as
`ModelActivationTimeout`. Aligning the two budgets (raising the Guardian
deadline or lowering caretaker's wake budget) is an operator/caretaker policy
decision, not a Guardian constant. A real typed refusal from caretaker (crash,
VRAM limit, start conflict) is not slowed down by any of this — it surfaces
immediately and is never held to the deadline.

**Two consequences worth knowing.**

* The activation call's **read** timeout is the deadline **plus 5 s**. That grace
  exists so the deadline verdict (typed, with the elapsed time) is always the one
  that fires; a transport read timeout would say less. Only `read` grows:
  `connect`, `write` and `pool` stay on the control timeout, because they bound a
  *different* failure. A management port that DROPs (firewall, dead host) answers
  nothing on connect, and letting a stalled handshake consume the activation
  deadline would report "the engine did not become ready in time" when the truth
  is "the daemon is unreachable" — which is what routes the request into the
  unavailable-daemon recovery and the llama-path local fallback.
* Clients must allow the wait too: a client whose own request timeout is shorter
  than `activation_deadline_seconds` will time out before Guardian answers. Nginx
  in this deployment is `proxy_read_timeout 1h`, so it is not the constraint.

## 16. `realtime` — WebSocket voice relay bounds and `realtime_url` (G5, 2026-12-29)

Source of record: `app/proxy/realtime.py`, `app/proxy/auth.py`
(`verify_websocket_api_key`), `app/config_loader.py:load_realtime_config`.
The route is `WEBSOCKET /v1/realtime`; the client contract is in
`docs/API_REFERENCE.md`.

**Provider field.** A cloud provider that declares `realtime_url` can serve
the route. The value is an `http(s)` URL; Guardian converts `https` to `wss`
and `http` to `ws`, appends exactly one `model` query parameter, and dials it
directly with the provider API key after the destination-policy check,
pinning the validated address while keeping Host/SNI at the configured
hostname. The field is one of the provider's own destinations for `destination_policy`
(structural validation at configuration load, DNS-aware check at handshake
time). Currently only `config/providers/openrouter.settings.yaml` declares one:
`https://openrouter.ai/api/alpha/realtime`. Providers without the field keep
returning `realtime_not_supported` for the WebSocket route.

**Global section.** Optional `realtime` section in `global.settings.yaml`:

```yaml
realtime:
  idle_timeout_seconds: 300
  max_message_bytes: 4000000
  connect_timeout_seconds: 10
```

| Key | Default | Bounds | Meaning |
| --- | --- | --- | --- |
| `realtime.idle_timeout_seconds` | `300` | `1`–`1800` | No frame in either direction for this long closes the session with code `1000`, reason `idle timeout` |
| `realtime.max_message_bytes` | `4000000` | `1024`–`20000000` | Per-frame ceiling in both directions; the upstream `max_size` is the same value. An oversized frame closes with code `1009` |
| `realtime.connect_timeout_seconds` | `10` | `1`–`60` | Upstream WebSocket handshake timeout |

Rules:

- Absent section/key → the documented default.
- Non-numeric or non-finite value → the default with a warning.
- Out-of-range value → clamped to the nearest bound; `0`/negative is not an
  "off" switch (clamped to the floor).
- Values are read per WebSocket handshake (`load_limits()`), so
  `POST /api/config/reload` retunes the next session without a restart;
  already-connected sessions keep the limits they started with.
- OpenRouter's own session limits remain in force (30-minute maximum, 5-minute
  idle close, one upstream provider per session). Guardian does not fail over
  mid-session and does not capture, log or meter payload frames in this
  release.
